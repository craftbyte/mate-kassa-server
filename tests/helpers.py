"""Test helpers: event builders, a device handle and the contract fixtures."""

import base64
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from till_server import catalogue, ledger
from till_server.db import Database
from till_server.events import utc_now, uuid7

CONTRACT_DIR = Path(__file__).resolve().parent.parent / "contract"

Item = tuple[str | None, str, int, int]  # product_id, name, qty, unit_price_cents


def load_contract(name: str) -> dict[str, Any]:
    return json.loads((CONTRACT_DIR / name).read_text(encoding="utf-8"))


def pin_hash(label: str) -> str:
    """A well-formed PHC string; different labels give different hashes."""
    digest = base64.b64encode(label.encode().ljust(32, b".")).decode().rstrip("=")
    return f"$argon2id$v=19$m=65536,t=3,p=1$c2FsdHNhbHRzYWx0c2FsdA${digest}"


@dataclass
class EventBuilder:
    """Builds valid envelopes for one origin device and counts its device_seq."""

    device_id: str
    location_id: str | None
    device_seq: int = 0

    def event(
        self,
        type: str,
        payload: dict[str, Any],
        *,
        account_id: str | None = None,
        amount: int = 0,
        id: str | None = None,
    ) -> dict[str, Any]:
        """Any event, known type or not. The typed builders below all end here."""
        self.device_seq += 1
        return {
            "id": id or uuid7(),
            "device_id": self.device_id,
            "device_seq": self.device_seq,
            "location_id": self.location_id,
            "created_at": utc_now(),
            "type": type,
            "account_id": account_id,
            "amount": amount,
            "payload": payload,
        }

    def account_created(self, name: str, account_id: str | None = None, **kw: Any) -> dict[str, Any]:
        """The new account's id is in the result's `account_id`."""
        return self.event("account_created", {"name": name}, account_id=account_id or uuid7(), **kw)

    def account_updated(self, account_id: str, fields: dict[str, Any], **kw: Any) -> dict[str, Any]:
        return self.event("account_updated", fields, account_id=account_id, **kw)

    def pin_set(self, account_id: str, pin_hash: str | None, **kw: Any) -> dict[str, Any]:
        return self.event("pin_set", {"pin_hash": pin_hash}, account_id=account_id, **kw)

    def sale(self, account_id: str | None, items: list[Item], **kw: Any) -> dict[str, Any]:
        """A balance sale, or a cash sale when `account_id` is None."""
        total = sum(qty * price for _, _, qty, price in items)
        payload = {
            "payment": "cash" if account_id is None else "balance",
            "total_cents": total,
            "items": [
                {"product_id": product_id, "name": name, "qty": qty, "unit_price_cents": price}
                for product_id, name, qty, price in items
            ],
        }
        amount = 0 if account_id is None else -total
        return self.event("sale", payload, account_id=account_id, amount=amount, **kw)

    def topup(
        self,
        account_id: str,
        cents: int,
        method: str = "cash",
        reference: str | None = None,
        **kw: Any,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"method": method, "amount_cents": cents}
        if reference is not None:
            payload["reference"] = reference
        return self.event("topup", payload, account_id=account_id, amount=cents, **kw)

    def adjustment(self, account_id: str, amount: int, note: str = "test", **kw: Any) -> dict[str, Any]:
        return self.event("adjustment", {"note": note}, account_id=account_id, amount=amount, **kw)

    def void(self, target: dict[str, Any], **kw: Any) -> dict[str, Any]:
        """A void of the given event, carrying the target's account."""
        payload = {"target_id": target["id"]}
        return self.event("void", payload, account_id=target["account_id"], **kw)


@dataclass
class TillDevice:
    """A registered till: its token, ready-made headers and an event builder."""

    device_id: str
    location_id: str
    token: str
    events: EventBuilder = field(init=False)

    def __post_init__(self) -> None:
        self.events = EventBuilder(self.device_id, self.location_id)

    @property
    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"}


class AdminClient(TestClient):
    """A TestClient that is logged in to /admin and knows its CSRF token."""

    csrf_token: str = ""

    def read_csrf_token(self) -> None:
        page = self.get("/admin/login").text
        self.csrf_token = re.search(r'name="csrf_token" value="([^"]+)"', page)[1]

    def post_form(self, url: str, data: dict[str, Any] | None = None, **kw: Any):
        """POST an HTML form with the CSRF token added."""
        return self.post(url, data={**(data or {}), "csrf_token": self.csrf_token}, **kw)


def push(client: TestClient, device: TillDevice, events: list[dict[str, Any]]):
    return client.post("/v1/events", json={"events": events}, headers=device.headers)


def pull_all(client: TestClient, device: TillDevice, limit: int = 1000) -> list[dict[str, Any]]:
    """Page through GET /v1/events from the start, the way a till does."""
    events: list[dict[str, Any]] = []
    after = 0
    while True:
        page = client.get(
            "/v1/events", params={"after": after, "limit": limit}, headers=device.headers
        ).json()
        events += page["events"]
        if not page["has_more"]:
            return events
        after = events[-1]["server_seq"]


def new_database(directory: Path | str) -> Database:
    """A migrated database without an app, with one till called `till-x`."""
    db = Database(Path(directory) / "till-server.db")
    db.migrate()
    with db.write() as conn:
        catalogue.create_location(conn, "kitchen", "Kitchen")
        catalogue.create_device(conn, "till-x", "Till X", "kitchen")
    return db


def apply_in_order(db: Database, events: list[dict[str, Any]]) -> None:
    """Store events in exactly this arrival order, one transaction each.

    Arrival order is free only across devices, so the events are re-labelled
    as coming from `till-x` with a fresh device_seq. Projections do not look
    at either field.
    """
    for seq, event in enumerate(events, start=1):
        relabelled = {**event, "device_id": "till-x", "device_seq": seq}
        with db.write() as conn:
            ledger.append_events(conn, "till-x", [relabelled])


def projection_state(db: Database) -> dict[str, Any]:
    """Everything the projections hold, for comparing two databases or runs."""
    with db.read() as conn:
        return _projection_state(conn)


def _card(row) -> dict[str, Any]:
    card = {"card_id": row["card_id"], "account_id": row["account_id"],
            "name": row["name"], "removed": bool(row["removed"]), "card_type": row["card_type"]}
    if row["fido_credential_id"] is not None:  # a FIDO2 key; a DESFire card has none
        card["fido_credential_id"] = row["fido_credential_id"]
        card["fido_public_key"] = row["fido_public_key"]
    return card


def _projection_state(conn) -> dict[str, Any]:
    return {
        "accounts": [
            tuple(row)
            for row in conn.execute(
                "SELECT account_id, name, shown_name, active, balance_cents, has_pin "
                "FROM accounts_shown ORDER BY account_id"
            )
        ],
        "account_rows": [tuple(row) for row in conn.execute("SELECT * FROM accounts ORDER BY account_id")],
        "voided": [row[0] for row in conn.execute("SELECT target_id FROM voided ORDER BY target_id")],
        "cards": [
            _card(row)
            for row in conn.execute(
                "SELECT card_id, account_id, name, removed, card_type, "
                "fido_credential_id, fido_public_key FROM cards ORDER BY card_id"
            )
        ],
        "pin_sets": {
            row["id"]: json.loads(row["payload"])["pin_hash"]
            for row in conn.execute("SELECT id, payload FROM events WHERE type = 'pin_set'")
        },
    }
