"""The event log: the one insert path, the pull query and the export.

Every function takes a connection from `Database.write()` or `Database.read()`,
so the caller decides what else belongs in the same transaction.
"""

import json
import sqlite3
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from typing import Any

from till_server import projections
from till_server.db import Database
from till_server.events import (
    SERVER_DEVICE_ID,
    Event,
    InvalidEvent,
    parse_envelope,
    utc_now,
    uuid7,
    validate_payload,
)

_ENVELOPE_COLUMNS = (
    "id, device_id, device_seq, location_id, created_at, type, account_id, amount, payload"
)


class RejectedBatch(Exception):
    """A batch broke a rule of POST /v1/events; nothing from it may be stored.

    `code` is the error code of spec section 2.5: wrong_device, seq_reused,
    seq_gap (with `expected`) or invalid_event.
    """

    def __init__(self, code: str, detail: str, expected: int | None = None) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail
        self.expected = expected


@dataclass(frozen=True)
class AppendResult:
    last_device_seq: int
    accepted: list[Event]  # the events that were new; duplicates are left out


def append_events(conn: sqlite3.Connection, device_id: str, raw_events: Sequence[Any]) -> AppendResult:
    """Apply rules 1 to 7 of POST /v1/events (2.5) and update the projections.

    Must run inside `Database.write()`. On `RejectedBatch` the caller lets the
    exception leave the `with` block, which rolls everything back (rule 7).
    The envelope is checked before the sequence rules, because those need a
    readable `id` and `device_seq`; the payload is checked after them, in the
    order the spec lists.
    """
    row = conn.execute(
        "SELECT last_device_seq FROM devices WHERE device_id = ?", (device_id,)
    ).fetchone()
    if row is None:
        raise LookupError(f"unknown device {device_id}")
    last_seq: int = row["last_device_seq"]
    received_at = utc_now()
    accepted: list[Event] = []

    for index, raw in enumerate(raw_events):
        where = f"events[{index}]"
        claimed = raw.get("device_id") if isinstance(raw, dict) else None
        if isinstance(claimed, str) and claimed != device_id:
            raise RejectedBatch("wrong_device", f"{where}: device_id does not match the token")
        try:
            event = parse_envelope(raw)
        except InvalidEvent as exc:
            raise RejectedBatch("invalid_event", f"{where}: {exc}") from None
        if conn.execute("SELECT 1 FROM events WHERE id = ?", (event.id,)).fetchone():
            continue
        if event.device_seq <= last_seq:
            raise RejectedBatch(
                "seq_reused", f"{where}: device_seq {event.device_seq} already holds another event"
            )
        if event.device_seq > last_seq + 1:
            raise RejectedBatch(
                "seq_gap", f"{where}: expected device_seq {last_seq + 1}", expected=last_seq + 1
            )
        try:
            validate_payload(event)
            # NaN and Infinity are not JSON, and a lone surrogate is not UTF-8;
            # stored, they would break every pull.
            payload_json = json.dumps(event.payload, ensure_ascii=False, allow_nan=False)
            payload_json.encode("utf-8")
        except InvalidEvent as exc:
            raise RejectedBatch("invalid_event", f"{where}: {exc}") from None
        except ValueError:  # UnicodeEncodeError is one too
            raise RejectedBatch("invalid_event", f"{where}: payload: not valid JSON") from None
        conn.execute(
            f"INSERT INTO events ({_ENVELOPE_COLUMNS}, received_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                event.id,
                event.device_id,
                event.device_seq,
                event.location_id,
                event.created_at,
                event.type,
                event.account_id,
                event.amount,
                payload_json,
                received_at,
            ),
        )
        last_seq = event.device_seq
        accepted.append(event)

    conn.execute("UPDATE devices SET last_device_seq = ? WHERE device_id = ?", (last_seq, device_id))
    projections.apply_events(conn, accepted)
    return AppendResult(last_device_seq=last_seq, accepted=accepted)


def append_server_event(
    conn: sqlite3.Connection,
    *,
    type: str,
    account_id: str | None,
    amount: int = 0,
    payload: dict[str, Any],
) -> Event:
    """Create an event in the admin UI's name and store it like a pushed one.

    The origin is the `server` device (device_no 0, no location) with its own
    device_seq counter. Raises `RejectedBatch("invalid_event", ...)` when the
    event breaks a structure rule, for example a malformed username.
    """
    (last_seq,) = conn.execute(
        "SELECT last_device_seq FROM devices WHERE device_id = ?", (SERVER_DEVICE_ID,)
    ).fetchone()
    raw = {
        "id": uuid7(),
        "device_id": SERVER_DEVICE_ID,
        "device_seq": last_seq + 1,
        "location_id": None,
        "created_at": utc_now(),
        "type": type,
        "account_id": account_id,
        "amount": amount,
        "payload": payload,
    }
    return append_events(conn, SERVER_DEVICE_ID, [raw]).accepted[0]


def head_server_seq(conn: sqlite3.Connection) -> int:
    """The greatest server_seq stored, or 0."""
    return conn.execute("SELECT coalesce(max(server_seq), 0) FROM events").fetchone()[0]


def events_after(conn: sqlite3.Connection, after: int, limit: int) -> list[dict[str, Any]]:
    """Up to `limit` envelopes with server_seq greater than `after`, ascending."""
    rows = conn.execute(
        f"SELECT {_ENVELOPE_COLUMNS}, server_seq FROM events "
        "WHERE server_seq > ? ORDER BY server_seq LIMIT ?",
        (after, limit),
    )
    return [_envelope(row) for row in rows]


def export_events(db: Database) -> Iterator[dict[str, Any]]:
    """Every event in server_seq order, ready for NDJSON, with no PIN hash in it.

    Each dict is the envelope plus `server_seq` and `received_at`. Every
    `pin_hash` in a payload is replaced by null (2.7).
    """
    with db.read() as conn:
        for row in conn.execute(
            f"SELECT {_ENVELOPE_COLUMNS}, server_seq, received_at FROM events ORDER BY server_seq"
        ):
            event = _envelope(row)
            if "pin_hash" in event["payload"]:
                event["payload"]["pin_hash"] = None
            event["received_at"] = row["received_at"]
            yield event


def _envelope(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "device_id": row["device_id"],
        "device_seq": row["device_seq"],
        "location_id": row["location_id"],
        "created_at": row["created_at"],
        "type": row["type"],
        "account_id": row["account_id"],
        "amount": row["amount"],
        "payload": json.loads(row["payload"]),
        "server_seq": row["server_seq"],
    }
