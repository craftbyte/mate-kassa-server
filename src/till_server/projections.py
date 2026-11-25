"""Projections of spec section 2.4: voids, balances, names, active flags, PINs.

Order independence comes from never updating a projection row in place. An
account row is always recomputed from all stored events of that account, so
the incremental result and a full rebuild are the same computation, whatever
order the events arrived in. At a few hundred accounts this is cheap.

Balance follows 2.4 to the letter: the sum of `amount` over the non-voided
events with that `account_id`, whatever their type. An event type this server
does not know yet therefore still moves the balance by its `amount`.
"""

import json
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass

from till_server.events import VOIDABLE_TYPES, Event

_VOIDABLE_SQL = ", ".join(f"'{name}'" for name in VOIDABLE_TYPES)


@dataclass(frozen=True)
class Account:
    """One account as the admin UI shows it. The PIN hash stays in the database."""

    account_id: str
    name: str | None  # None: a missing account, shown as "Unknown account"
    shown_name: str | None  # name, or name#2, name#3, ... on a username clash
    active: bool
    balance_cents: int
    has_pin: bool


def apply_events(conn: sqlite3.Connection, events: Iterable[Event]) -> None:
    """Bring the projections up to date with events that were just inserted."""
    touched: set[str] = set()
    for event in events:
        if event.account_id is not None:
            touched.add(event.account_id)
        if event.type == "void":
            touched |= _void(conn, event.payload["target_id"])
        elif event.type in VOIDABLE_TYPES and _has_void(conn, event.id):
            conn.execute("INSERT OR IGNORE INTO voided (target_id) VALUES (?)", (event.id,))
    for account_id in sorted(touched):
        _refresh_account(conn, account_id)


def rebuild_projections(conn: sqlite3.Connection) -> None:
    """Recompute every projection from the events table alone."""
    conn.execute("DELETE FROM voided")
    conn.execute("DELETE FROM accounts")
    conn.execute(
        "INSERT INTO voided (target_id) "
        "SELECT DISTINCT target.id FROM events AS void "
        "JOIN events AS target ON target.id = json_extract(void.payload, '$.target_id') "
        f"WHERE void.type = 'void' AND target.type IN ({_VOIDABLE_SQL})"
    )
    rows = conn.execute(
        "SELECT DISTINCT account_id FROM events WHERE account_id IS NOT NULL ORDER BY account_id"
    ).fetchall()
    for (account_id,) in rows:
        _refresh_account(conn, account_id)


def _void(conn: sqlite3.Connection, target_id: str) -> set[str]:
    """Mark a target voided if it is here and voidable; return the account it changes."""
    target = conn.execute(
        f"SELECT account_id FROM events WHERE id = ? AND type IN ({_VOIDABLE_SQL})", (target_id,)
    ).fetchone()
    if target is None:
        return set()  # not arrived yet, or a type that cannot be voided
    conn.execute("INSERT OR IGNORE INTO voided (target_id) VALUES (?)", (target_id,))
    return {target["account_id"]} - {None}


def _has_void(conn: sqlite3.Connection, target_id: str) -> bool:
    """True when a void of this target arrived before the target did."""
    row = conn.execute(
        "SELECT 1 FROM events WHERE type = 'void' AND json_extract(payload, '$.target_id') = ?",
        (target_id,),
    ).fetchone()
    return row is not None


def _refresh_account(conn: sqlite3.Connection, account_id: str) -> None:
    """Recompute one account row from its events, and scrub its older PIN hashes."""
    name: str | None = None
    active = True
    pin_sets: list[tuple[int, dict]] = []
    updates: list[dict] = []
    # Ascending id, so that a later assignment is the one with the greater id.
    for row in conn.execute(
        "SELECT server_seq, type, payload FROM events WHERE account_id = ? "
        "AND type IN ('account_created', 'account_updated', 'pin_set') ORDER BY id",
        (account_id,),
    ):
        payload = json.loads(row["payload"])
        if row["type"] == "account_created":
            name = payload["name"]
        elif row["type"] == "account_updated":
            updates.append(payload)
        else:
            pin_sets.append((row["server_seq"], payload))
    for payload in updates:  # any account_updated beats account_created
        name = payload.get("name", name)
        active = payload.get("active", active)

    pin_hash = pin_sets[-1][1]["pin_hash"] if pin_sets else None
    for server_seq, payload in pin_sets[:-1]:
        if payload["pin_hash"] is not None:
            scrubbed = json.dumps({**payload, "pin_hash": None}, ensure_ascii=False)
            conn.execute("UPDATE events SET payload = ? WHERE server_seq = ?", (scrubbed, server_seq))

    (balance,) = conn.execute(
        "SELECT coalesce(sum(amount), 0) FROM events "
        "WHERE account_id = ? AND id NOT IN (SELECT target_id FROM voided)",
        (account_id,),
    ).fetchone()
    conn.execute(
        "INSERT OR REPLACE INTO accounts (account_id, name, active, balance_cents, pin_hash) "
        "VALUES (?, ?, ?, ?, ?)",
        (account_id, name, int(active), balance, pin_hash),
    )


_ACCOUNT_COLUMNS = "account_id, name, shown_name, active, balance_cents, has_pin"


def _account(row: sqlite3.Row) -> Account:
    return Account(
        account_id=row["account_id"],
        name=row["name"],
        shown_name=row["shown_name"],
        active=bool(row["active"]),
        balance_cents=row["balance_cents"],
        has_pin=bool(row["has_pin"]),
    )


def list_accounts(conn: sqlite3.Connection) -> list[Account]:
    """Every account, most negative balance first."""
    rows = conn.execute(
        f"SELECT {_ACCOUNT_COLUMNS} FROM accounts_shown ORDER BY balance_cents, account_id"
    )
    return [_account(row) for row in rows]


def get_account(conn: sqlite3.Connection, account_id: str) -> Account | None:
    row = conn.execute(
        f"SELECT {_ACCOUNT_COLUMNS} FROM accounts_shown WHERE account_id = ?", (account_id,)
    ).fetchone()
    return _account(row) if row else None


def find_account_by_name(conn: sqlite3.Connection, shown_name: str) -> Account | None:
    """Look an account up the way a till does: by the name it is shown under.

    `find_account_by_name(conn, "ana") is not None` also answers "is the
    username ana taken", because one holder always keeps the plain name.
    """
    row = conn.execute(
        f"SELECT {_ACCOUNT_COLUMNS} FROM accounts_shown WHERE shown_name = ?", (shown_name,)
    ).fetchone()
    return _account(row) if row else None


def is_voided(conn: sqlite3.Connection, event_id: str) -> bool:
    row = conn.execute("SELECT 1 FROM voided WHERE target_id = ?", (event_id,)).fetchone()
    return row is not None
