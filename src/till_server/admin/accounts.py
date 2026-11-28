"""Admin account pages: the list, and one account with its history and actions.

Nothing here writes to an account directly. Every change is an event of spec
section 2.3 appended through `ledger.append_server_event`, so the projections
follow in the same transaction and tills receive it on their next pull.

The routes carry no prefix or dependencies of their own: `admin/pages.py`
includes this router into the protected /admin router.
"""

import json
import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated, Any

from fastapi import APIRouter, Form, HTTPException, Request, Response
from fastapi.responses import RedirectResponse

from till_server import ledger, projections
from till_server.admin.forms import FormError, parse_euros, render
from till_server.events import USERNAME_PATTERN, VOIDABLE_TYPES, uuid7
from till_server.projections import Account

router = APIRouter()

Text = Annotated[str, Form()]
_USERNAME = re.compile(USERNAME_PATTERN)
_SORTS: dict[str, Callable[[Account], Any]] = {
    "balance": lambda account: account.balance_cents,
    "-balance": lambda account: -account.balance_cents,
    # Unknown accounts have no name; they go last.
    "name": lambda account: (account.shown_name is None, account.shown_name or ""),
}


def _free_username(conn: sqlite3.Connection, raw_name: str, account_id: str | None = None) -> str:
    """Trim and lowercase a username, and refuse it when malformed or taken.

    `account_id` is the account being renamed; holding the name already is fine.
    """
    name = raw_name.strip().lower()
    if not _USERNAME.match(name):
        raise FormError("invalid_name")
    holder = projections.find_account_by_name(conn, name)
    if holder is not None and holder.account_id != account_id:
        raise FormError("name_taken")
    return name


# --- list --------------------------------------------------------------------


def _list_page(request: Request, error: str | None = None, entered_name: str = "") -> Response:
    query = request.query_params.get("q", "").strip().lower()
    sort = request.query_params.get("sort", "balance")
    if sort not in _SORTS:
        sort = "balance"
    with request.app.state.db.read() as conn:
        accounts = projections.list_accounts(conn)
    if query:
        accounts = [account for account in accounts if query in (account.shown_name or "")]
    context = {
        "nav": "accounts",
        "accounts": sorted(accounts, key=_SORTS[sort]),  # stable: ties stay in id order
        "q": query,
        "sort": sort,
        "error": error,
        "entered_name": entered_name,
    }
    return render(request, "accounts.html", context, status=400 if error else 200)


@router.get("/accounts")
def account_list(request: Request) -> Response:
    return _list_page(request)


@router.post("/accounts")
def create_account(request: Request, name: Text = "") -> Response:
    account_id = uuid7()
    try:
        with request.app.state.db.write() as conn:
            username = _free_username(conn, name)
            ledger.append_server_event(
                conn, type="account_created", account_id=account_id, payload={"name": username}
            )
    except FormError as exc:
        return _list_page(request, exc.code, entered_name=name)
    return RedirectResponse(f"/admin/accounts/{account_id}", status_code=303)


# --- detail ------------------------------------------------------------------


@dataclass(frozen=True)
class HistoryRow:
    """One event of an account, as the history table shows it."""

    id: str
    created_at: str
    device_id: str
    location_id: str | None
    type: str
    amount: int
    payload: dict[str, Any]  # empty for pin_set: a PIN hash never reaches a template
    voided: bool

    @property
    def voidable(self) -> bool:
        return self.type in VOIDABLE_TYPES and not self.voided


def _history(conn: sqlite3.Connection, account_id: str) -> list[HistoryRow]:
    """The account's events, newest first by the origin clock."""
    rows = conn.execute(
        "SELECT e.id, e.created_at, e.device_id, e.location_id, e.type, e.amount, e.payload, "
        "v.target_id IS NOT NULL AS voided "
        "FROM events AS e LEFT JOIN voided AS v ON v.target_id = e.id "
        "WHERE e.account_id = ? ORDER BY e.created_at DESC, e.server_seq DESC",
        (account_id,),
    )
    return [
        HistoryRow(
            id=row["id"],
            created_at=row["created_at"],
            device_id=row["device_id"],
            location_id=row["location_id"],
            type=row["type"],
            amount=row["amount"],
            payload={} if row["type"] == "pin_set" else json.loads(row["payload"]),
            voided=bool(row["voided"]),
        )
        for row in rows
    ]


def _detail_page(request: Request, account_id: str, error: str | None = None) -> Response:
    with request.app.state.db.read() as conn:
        account = projections.get_account(conn, account_id)
        if account is None:
            raise HTTPException(status_code=404)
        history = _history(conn, account_id)
        cards = projections.list_cards(conn, account_id)
    context = {
        "nav": "accounts", "account": account, "history": history, "cards": cards, "error": error,
    }
    return render(request, "account.html", context, status=400 if error else 200)


@router.get("/accounts/{account_id}")
def account_detail(request: Request, account_id: str) -> Response:
    return _detail_page(request, account_id)


def _change(
    request: Request, account_id: str, write: Callable[[sqlite3.Connection, Account], None]
) -> Response:
    """Run one account action in a write transaction and answer the form.

    `write` appends the events. A `FormError` from it, or an event the ledger
    refuses as malformed, rolls everything back and shows the page with an error.
    """
    try:
        with request.app.state.db.write() as conn:
            account = projections.get_account(conn, account_id)
            if account is None:
                raise HTTPException(status_code=404)
            write(conn, account)
    except FormError as exc:
        return _detail_page(request, account_id, exc.code)
    except ledger.RejectedBatch:
        return _detail_page(request, account_id, "invalid_value")
    return RedirectResponse(f"/admin/accounts/{account_id}", status_code=303)


@router.post("/accounts/{account_id}/rename")
def rename(request: Request, account_id: str, name: Text = "") -> Response:
    def write(conn: sqlite3.Connection, account: Account) -> None:
        username = _free_username(conn, name, account_id)
        if username != account.name:
            ledger.append_server_event(
                conn, type="account_updated", account_id=account_id, payload={"name": username}
            )

    return _change(request, account_id, write)


@router.post("/accounts/{account_id}/active")
def set_active(request: Request, account_id: str, active: Text = "") -> Response:
    """`active` is "1" to reactivate; anything else deactivates."""

    def write(conn: sqlite3.Connection, account: Account) -> None:
        ledger.append_server_event(
            conn, type="account_updated", account_id=account_id, payload={"active": active == "1"}
        )

    return _change(request, account_id, write)


@router.post("/accounts/{account_id}/clear-pin")
def clear_pin(request: Request, account_id: str) -> Response:
    """For a forgotten PIN. The member sets a new one at a till."""

    def write(conn: sqlite3.Connection, account: Account) -> None:
        ledger.append_server_event(
            conn, type="pin_set", account_id=account_id, payload={"pin_hash": None}
        )

    return _change(request, account_id, write)


@router.post("/accounts/{account_id}/remove-card")
def remove_card(request: Request, account_id: str, card_id: Text = "") -> Response:
    """For a lost card. Every till stops accepting it with its next sync."""

    def write(conn: sqlite3.Connection, account: Account) -> None:
        cards = {card.card_id: card for card in projections.list_cards(conn, account_id)}
        if card_id not in cards:
            raise FormError("unknown_card")
        if not cards[card_id].removed:
            ledger.append_server_event(
                conn, type="card_removed", account_id=account_id, payload={"card_id": card_id}
            )

    return _change(request, account_id, write)


@router.post("/accounts/{account_id}/topup")
def topup(
    request: Request, account_id: str, amount: Text = "", method: Text = "", reference: Text = ""
) -> Response:
    def write(conn: sqlite3.Connection, account: Account) -> None:
        cents = parse_euros(amount)
        if cents <= 0:
            raise FormError("invalid_amount")
        if method not in ("cash", "bank"):
            raise FormError("invalid_value")
        payload: dict[str, Any] = {"method": method, "amount_cents": cents}
        if reference.strip():
            payload["reference"] = reference.strip()
        ledger.append_server_event(
            conn, type="topup", account_id=account_id, amount=cents, payload=payload
        )

    return _change(request, account_id, write)


@router.post("/accounts/{account_id}/adjustment")
def adjustment(request: Request, account_id: str, amount: Text = "", note: Text = "") -> Response:
    def write(conn: sqlite3.Connection, account: Account) -> None:
        cents = parse_euros(amount, signed=True)
        if not note.strip():
            raise FormError("note_required")
        ledger.append_server_event(
            conn,
            type="adjustment",
            account_id=account_id,
            amount=cents,
            payload={"note": note.strip()},
        )

    return _change(request, account_id, write)


@router.post("/accounts/{account_id}/void")
def void(request: Request, account_id: str, event_id: Text = "", reason: Text = "") -> Response:
    """Void one sale, top-up or adjustment of this account."""

    def write(conn: sqlite3.Connection, account: Account) -> None:
        target = conn.execute(
            "SELECT type FROM events WHERE id = ? AND account_id = ?", (event_id, account_id)
        ).fetchone()
        if target is None or target["type"] not in VOIDABLE_TYPES:
            raise FormError("not_voidable")
        if projections.is_voided(conn, event_id):
            raise FormError("already_voided")
        payload = {"target_id": event_id}
        if reason.strip():
            payload["reason"] = reason.strip()
        ledger.append_server_event(conn, type="void", account_id=account_id, payload=payload)

    return _change(request, account_id, write)
