"""Report queries: sales, top-ups and balances (spec section 4).

Periods are local calendar days, weeks and months in the configured time zone.
`created_at` is always UTC in one fixed format, so a date range becomes a pair
of UTC strings for the query, and each event is then filed under the local day
its instant falls on. A sale at 23:30 UTC belongs to the next day in Ljubljana.

Like the tills, reports trust the origin clock (spec section 7).
"""

import json
import sqlite3
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from typing import Literal

Grouping = Literal["day", "week", "month"]
GROUPINGS: tuple[Grouping, ...] = ("day", "week", "month")


@dataclass(kw_only=True)
class SalesFigures:
    """Units and revenue, split by how the sale was paid."""

    balance_units: int = 0
    balance_cents: int = 0
    cash_units: int = 0
    cash_cents: int = 0

    @property
    def units(self) -> int:
        return self.balance_units + self.cash_units

    @property
    def revenue_cents(self) -> int:
        return self.balance_cents + self.cash_cents

    def add(self, payment: str, units: int, cents: int) -> None:
        if payment == "cash":
            self.cash_units += units
            self.cash_cents += cents
        else:
            self.balance_units += units
            self.balance_cents += cents


@dataclass(kw_only=True)
class SalesRow(SalesFigures):
    """One product at one location in one period."""

    period: str  # the day, the first day of the week, or YYYY-MM
    location_id: str | None
    location_name: str | None  # the id itself when the catalogue has no such location
    product_id: str | None  # None: all custom-amount items together
    product_name: str | None  # None for the custom row


@dataclass(frozen=True)
class SalesReport:
    rows: list[SalesRow]
    totals: SalesFigures


@dataclass(frozen=True)
class TopupRow:
    event_id: str
    created_at: str  # UTC, as stored
    local_date: str  # YYYY-MM-DD in the report time zone
    local_time: str  # HH:MM:SS in the report time zone
    account_id: str
    account_name: str | None  # shown name; None for an unknown account
    amount_cents: int
    method: str
    reference: str | None
    voided: bool


def sales_report(
    conn: sqlite3.Connection,
    *,
    tz: tzinfo,
    week_start: int,
    first_day: date,
    last_day: date,
    group: Grouping = "day",
    location_id: str | None = None,
) -> SalesReport:
    """Items of non-voided sales from `first_day` to `last_day`, both included.

    Counted as 2.4 says: by the sale's location, the item's product_id and the
    sale's created_at. A product is labelled with its current catalogue name;
    a product the catalogue does not know gets the name copied into its most
    recent sale item. Items without a product_id form one custom row per
    location and period, whatever name they carry.

    With weeks or months, a period that the range cuts short only counts the
    days inside the range.
    """
    after, before = _utc_bounds(tz, first_day, last_day)
    sql = (
        "SELECT location_id, created_at, payload FROM events "
        "WHERE type = 'sale' AND created_at >= ? AND created_at < ? "
        "AND id NOT IN (SELECT target_id FROM voided)"
    )
    parameters: list[str] = [after, before]
    if location_id is not None:
        sql += " AND location_id = ?"
        parameters.append(location_id)

    location_names = dict(conn.execute("SELECT id, name FROM locations").fetchall())
    product_names = dict(conn.execute("SELECT id, name FROM products").fetchall())
    copied_names: dict[str, str] = {}
    rows: dict[tuple[str, str | None, str | None], SalesRow] = {}
    totals = SalesFigures()

    for event in conn.execute(sql + " ORDER BY created_at, id", parameters):
        payload = json.loads(event["payload"])
        period = _period(_local(event["created_at"], tz).date(), group, week_start)
        location = event["location_id"]
        for item in payload["items"]:
            product = item["product_id"]
            if product is not None:
                copied_names[product] = item["name"]  # the latest sale wins
            row = rows.get((period, location, product))
            if row is None:
                row = rows[period, location, product] = SalesRow(
                    period=period,
                    location_id=location,
                    location_name=location_names.get(location, location),
                    product_id=product,
                    product_name=None,
                )
            cents = item["qty"] * item["unit_price_cents"]
            row.add(payload["payment"], item["qty"], cents)
            totals.add(payload["payment"], item["qty"], cents)

    for row in rows.values():
        if row.product_id is not None:
            row.product_name = product_names.get(row.product_id, copied_names[row.product_id])
    return SalesReport(rows=sorted(rows.values(), key=_sales_order), totals=totals)


def topups_report(
    conn: sqlite3.Connection, *, tz: tzinfo, first_day: date, last_day: date
) -> list[TopupRow]:
    """Every top-up from `first_day` to `last_day`, voided ones included, oldest first."""
    after, before = _utc_bounds(tz, first_day, last_day)
    found = conn.execute(
        "SELECT events.id, events.created_at, events.account_id, events.amount, events.payload, "
        "accounts_shown.shown_name, voided.target_id IS NOT NULL AS voided "
        "FROM events "
        "LEFT JOIN accounts_shown ON accounts_shown.account_id = events.account_id "
        "LEFT JOIN voided ON voided.target_id = events.id "
        "WHERE events.type = 'topup' AND events.created_at >= ? AND events.created_at < ? "
        "ORDER BY events.created_at, events.id",
        (after, before),
    )
    rows = []
    for event in found:
        payload = json.loads(event["payload"])
        local = _local(event["created_at"], tz)
        rows.append(
            TopupRow(
                event_id=event["id"],
                created_at=event["created_at"],
                local_date=local.date().isoformat(),
                local_time=local.time().isoformat(timespec="seconds"),
                account_id=event["account_id"],
                account_name=event["shown_name"],
                amount_cents=event["amount"],
                method=payload["method"],
                reference=payload.get("reference"),
                voided=bool(event["voided"]),
            )
        )
    return rows


def euros(cents: int) -> str:
    """Cents as euros with two decimals and no currency sign: -1250 gives "-12.50"."""
    sign = "-" if cents < 0 else ""
    whole, fraction = divmod(abs(cents), 100)
    return f"{sign}{whole}.{fraction:02d}"


def _utc_bounds(tz: tzinfo, first_day: date, last_day: date) -> tuple[str, str]:
    """The range as UTC strings: from local midnight, up to the next local midnight."""
    start = datetime.combine(first_day, time(), tz)
    end = datetime.combine(last_day + timedelta(days=1), time(), tz)
    return _utc_string(start), _utc_string(end)


def _utc_string(moment: datetime) -> str:
    """In the format of `created_at`, so that plain string comparison orders by time."""
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _local(created_at: str, tz: tzinfo) -> datetime:
    return datetime.fromisoformat(created_at).astimezone(tz)


def _period(day: date, group: Grouping, week_start: int) -> str:
    if group == "month":
        return day.strftime("%Y-%m")
    if group == "week":
        day -= timedelta(days=(day.weekday() - week_start) % 7)
    return day.isoformat()


def _sales_order(row: SalesRow) -> tuple[str, str, bool, str]:
    """By period, then location, then product name, with the custom row last."""
    return (row.period, row.location_name or "", row.product_id is None, row.product_name or "")
