"""Report pages, CSV downloads and the JSON under /admin/api/reports/.

Each report has three addresses that show the same rows:

    /admin/reports/<name>          HTML table
    /admin/reports/<name>.csv      CSV download
    /admin/api/reports/<name>      JSON

Query parameters (sales and top-ups): `from` and `to` are local dates as
YYYY-MM-DD, both included; the default is the last 30 days. Sales also takes
`group` (day, week or month) and `location` (a location id). A bad parameter
gives 422 with `{"error", "detail"}`; the HTML page shows the form again.

A CSV has a header row named like the JSON keys, money as integer cents plus a
`*_eur` column, and no totals row, so that a column can be summed. Totals are
in the HTML table and in the JSON.

The event log is NDJSON at /admin/api/reports/events.
"""

import csv
import io
import json
from collections.abc import AsyncIterator, Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from itertools import islice
from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse

from till_server import catalogue, ledger, projections, reports
from till_server.admin import require_admin, templates, verify_csrf
from till_server.config import Settings
from till_server.db import Database

DEFAULT_RANGE_DAYS = 30
EXPORT_BATCH = 500

# A CSV has no template, so these two labels live here. The pages have their own.
CSV_CUSTOM_PRODUCT = "Custom"
CSV_UNKNOWN_ACCOUNT = "Unknown account"

router = APIRouter(prefix="/admin", dependencies=[Depends(require_admin), Depends(verify_csrf)])


class BadParameter(Exception):
    """A query parameter is wrong. Templates turn `code` into text; the API sends both."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class DateRange:
    first_day: date
    last_day: date

    def as_query(self) -> dict[str, str]:
        return {"from": self.first_day.isoformat(), "to": self.last_day.isoformat()}


@dataclass(frozen=True)
class SalesQuery:
    days: DateRange
    group: reports.Grouping
    location_id: str | None

    def as_query(self) -> dict[str, str]:
        return {**self.days.as_query(), "group": self.group, "location": self.location_id or ""}


# --- pages -------------------------------------------------------------------


@router.get("/reports")
def reports_index(request: Request) -> Response:
    return templates.TemplateResponse(request, "report.html", {"nav": "reports"})


@router.get("/reports/sales")
def sales_page(request: Request) -> Response:
    with _db(request).read() as conn:
        context: dict[str, Any] = {
            "nav": "reports",
            "euros": reports.euros,
            "groupings": reports.GROUPINGS,
            "locations": catalogue.list_locations(conn),
        }
        try:
            query = _sales_query(request)
        except BadParameter as exc:
            return _form_again(request, "report_sales.html", context, exc)
        report = _sales_report(conn, request, query)
    context |= {"form": query.as_query(), "query": urlencode(query.as_query()), "report": report}
    return templates.TemplateResponse(request, "report_sales.html", context)


@router.get("/reports/topups")
def topups_page(request: Request) -> Response:
    context: dict[str, Any] = {"nav": "reports", "euros": reports.euros}
    try:
        days = _date_range(request)
    except BadParameter as exc:
        return _form_again(request, "report_topups.html", context, exc)
    rows = _topups(request, days)
    context |= {
        "form": days.as_query(),
        "query": urlencode(days.as_query()),
        "rows": rows,
        "total_cents": _topups_total(rows),
    }
    return templates.TemplateResponse(request, "report_topups.html", context)


@router.get("/reports/balances")
def balances_page(request: Request) -> Response:
    accounts = _accounts(request)
    context = {
        "nav": "reports",
        "euros": reports.euros,
        "accounts": accounts,
        "total_cents": sum(account.balance_cents for account in accounts),
    }
    return templates.TemplateResponse(request, "report_balances.html", context)


# --- CSV ---------------------------------------------------------------------


@router.get("/reports/sales.csv")
def sales_csv(request: Request) -> Response:
    try:
        query = _sales_query(request)
    except BadParameter as exc:
        return _refusal(exc)
    with _db(request).read() as conn:
        report = _sales_report(conn, request, query)
    rows = []
    for row in report.rows:
        cells = _sales_row(row)
        if row.product_id is None:
            cells["product_name"] = CSV_CUSTOM_PRODUCT
        rows.append(cells | {"revenue_eur": reports.euros(row.revenue_cents)})
    columns = [
        "period",
        "location_id",
        "location_name",
        "product_id",
        "product_name",
        "balance_units",
        "balance_cents",
        "cash_units",
        "cash_cents",
        "units",
        "revenue_cents",
        "revenue_eur",
    ]
    return _csv("sales.csv", columns, rows)


@router.get("/reports/topups.csv")
def topups_csv(request: Request) -> Response:
    try:
        days = _date_range(request)
    except BadParameter as exc:
        return _refusal(exc)
    rows = []
    for row in _topups(request, days):
        cells = _topup_row(row)
        cells["account_name"] = row.account_name or CSV_UNKNOWN_ACCOUNT
        rows.append(cells | {"amount_eur": reports.euros(row.amount_cents)})
    columns = [
        "date",
        "time",
        "account_name",
        "amount_cents",
        "amount_eur",
        "method",
        "reference",
        "voided",
        "account_id",
        "event_id",
        "created_at",
    ]
    return _csv("topups.csv", columns, rows)


@router.get("/reports/balances.csv")
def balances_csv(request: Request) -> Response:
    rows = []
    for account in _accounts(request):
        cells = _balance_row(account)
        cells["account_name"] = account.shown_name or CSV_UNKNOWN_ACCOUNT
        rows.append(cells | {"balance_eur": reports.euros(account.balance_cents)})
    columns = ["account_id", "account_name", "active", "balance_cents", "balance_eur"]
    return _csv("balances.csv", columns, rows)


# --- JSON --------------------------------------------------------------------


@router.get("/api/reports/sales")
def sales_json(request: Request) -> Response:
    try:
        query = _sales_query(request)
    except BadParameter as exc:
        return _refusal(exc)
    with _db(request).read() as conn:
        report = _sales_report(conn, request, query)
    return JSONResponse(
        {
            **query.days.as_query(),
            "group": query.group,
            "location_id": query.location_id,
            "timezone": _settings(request).timezone,
            "rows": [_sales_row(row) for row in report.rows],
            "totals": _sales_figures(report.totals),
        }
    )


@router.get("/api/reports/topups")
def topups_json(request: Request) -> Response:
    try:
        days = _date_range(request)
    except BadParameter as exc:
        return _refusal(exc)
    rows = _topups(request, days)
    return JSONResponse(
        {
            **days.as_query(),
            "timezone": _settings(request).timezone,
            "rows": [_topup_row(row) for row in rows],
            "total_cents": _topups_total(rows),
        }
    )


@router.get("/api/reports/balances")
def balances_json(request: Request) -> Response:
    accounts = _accounts(request)
    return JSONResponse(
        {
            "rows": [_balance_row(account) for account in accounts],
            "total_cents": sum(account.balance_cents for account in accounts),
        }
    )


@router.get("/api/reports/events")
def events_ndjson(request: Request) -> Response:
    """The raw log, one event per line, with every pin_hash replaced by null."""
    return StreamingResponse(
        _ndjson(_db(request)),
        media_type="application/x-ndjson",
        headers={"Content-Disposition": 'attachment; filename="events.ndjson"'},
    )


async def _ndjson(db: Database) -> AsyncIterator[str]:
    # An async generator on purpose: it runs on the event loop's one thread. A
    # plain generator would be resumed on changing worker threads, and a SQLite
    # connection refuses to be used from a thread that did not open it. Each
    # step reads only a small batch, so the loop is never held for long.
    events = ledger.export_events(db)
    try:
        while batch := list(islice(events, EXPORT_BATCH)):
            yield "".join(json.dumps(event, ensure_ascii=False) + "\n" for event in batch)
    finally:
        events.close()  # ends the read transaction, also when the client goes away


# --- query parameters --------------------------------------------------------


def _date_range(request: Request) -> DateRange:
    """`from` and `to`. Without `to` the range ends today; without `from` it spans 30 days."""
    first_day = _date_parameter(request, "from")
    last_day = _date_parameter(request, "to")
    if last_day is None:
        last_day = datetime.now(_settings(request).tzinfo).date()
    if first_day is None:
        first_day = last_day - timedelta(days=DEFAULT_RANGE_DAYS)
    if first_day > last_day:
        raise BadParameter("from_after_to", "from: must not be after to")
    return DateRange(first_day, last_day)


def _date_parameter(request: Request, name: str) -> date | None:
    value = request.query_params.get(name, "")
    if not value:
        return None
    try:
        day = datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        day = None
    # The year limits keep date arithmetic away from the ends of the calendar.
    if day is None or not 2000 <= day.year <= 2999:
        detail = f"{name}: not a date from 2000 to 2999, expected YYYY-MM-DD"
        raise BadParameter("invalid_date", detail)
    return day


def _sales_query(request: Request) -> SalesQuery:
    days = _date_range(request)
    group = request.query_params.get("group") or "day"
    if group not in reports.GROUPINGS:
        raise BadParameter("invalid_group", "group: must be day, week or month")
    # Not checked against the catalogue: tills may sell at a location the
    # server has never heard of (2.5 rule 6), and the report must reach it.
    return SalesQuery(days, group, request.query_params.get("location") or None)


def _form_again(
    request: Request, template: str, context: dict[str, Any], problem: BadParameter
) -> Response:
    """The report page with the values as typed and the problem, but no table."""
    context |= {"form": request.query_params, "problem": problem.code}
    return templates.TemplateResponse(request, template, context, status_code=422)


def _refusal(problem: BadParameter) -> Response:
    return JSONResponse({"error": problem.code, "detail": problem.detail}, status_code=422)


# --- data --------------------------------------------------------------------


def _db(request: Request) -> Database:
    return request.app.state.db


def _settings(request: Request) -> Settings:
    return request.app.state.settings


def _sales_report(conn: Any, request: Request, query: SalesQuery) -> reports.SalesReport:
    settings = _settings(request)
    return reports.sales_report(
        conn,
        tz=settings.tzinfo,
        week_start=settings.week_start,
        first_day=query.days.first_day,
        last_day=query.days.last_day,
        group=query.group,
        location_id=query.location_id,
    )


def _topups(request: Request, days: DateRange) -> list[reports.TopupRow]:
    with _db(request).read() as conn:
        return reports.topups_report(
            conn,
            tz=_settings(request).tzinfo,
            first_day=days.first_day,
            last_day=days.last_day,
        )


def _topups_total(rows: Iterable[reports.TopupRow]) -> int:
    """What the top-ups added to balances: voided ones do not count."""
    return sum(row.amount_cents for row in rows if not row.voided)


def _accounts(request: Request) -> list[projections.Account]:
    """Every account, most negative balance first, missing accounts included."""
    with _db(request).read() as conn:
        return projections.list_accounts(conn)


# --- rows as JSON objects; the CSV columns carry the same names ---------------


def _sales_figures(figures: reports.SalesFigures) -> dict[str, int]:
    return {
        "balance_units": figures.balance_units,
        "balance_cents": figures.balance_cents,
        "cash_units": figures.cash_units,
        "cash_cents": figures.cash_cents,
        "units": figures.units,
        "revenue_cents": figures.revenue_cents,
    }


def _sales_row(row: reports.SalesRow) -> dict[str, Any]:
    return {
        "period": row.period,
        "location_id": row.location_id,
        "location_name": row.location_name,
        "product_id": row.product_id,
        "product_name": row.product_name,
        **_sales_figures(row),
    }


def _topup_row(row: reports.TopupRow) -> dict[str, Any]:
    return {
        "event_id": row.event_id,
        "created_at": row.created_at,
        "date": row.local_date,
        "time": row.local_time,
        "account_id": row.account_id,
        "account_name": row.account_name,
        "amount_cents": row.amount_cents,
        "method": row.method,
        "reference": row.reference,
        "voided": row.voided,
    }


def _balance_row(account: projections.Account) -> dict[str, Any]:
    return {
        "account_id": account.account_id,
        "account_name": account.shown_name,
        "active": account.active,
        "balance_cents": account.balance_cents,
    }


def _csv(filename: str, columns: list[str], rows: Iterable[dict[str, Any]]) -> Response:
    """A CSV download: a header row, then one line per row. None is an empty cell."""
    text = io.StringIO()
    writer = csv.DictWriter(text, fieldnames=columns)
    writer.writeheader()
    for row in rows:
        writer.writerow({name: _csv_cell(value) for name, value in row.items()})
    return Response(
        text.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _csv_cell(value: Any) -> Any:
    return str(value).lower() if isinstance(value, bool) else value
