"""Reports (spec section 4), with acceptance tests 13 and 19 of section 6.

The sales fixture is small enough to add up by hand. The time zone is
Europe/Ljubljana, which is UTC+1 in late November, and 30 November 2026 is a
Monday. Cola is in the catalogue as "Cola 0.5 l"; chips are not.

    #  till     created_at (UTC)   local day    payment  items
    1  kitchen  11-27 23:00        Sat 11-28    cash     custom 1 x 70
    2  kitchen  11-28 12:00        Sat 11-28    balance  cola 2 x 250, custom 1 x 130
    3  kitchen  11-28 13:00        Sat 11-28    cash     cola 1 x 250, chips 1 x 150
    4  bar      11-28 14:00        Sat 11-28    cash     cola 3 x 250
    5  kitchen  11-28 15:00        Sat 11-28    balance  cola 5 x 250          VOIDED
    6  kitchen  11-29 23:30        Mon 11-30    balance  cola 1 x 250, custom 2 x 100
    7  bar      11-30 23:30        Tue 12-01    cash     cola 1 x 300, custom 1 x 50

Sale 1 sits exactly on a local midnight, sale 6 crosses a day and a week
boundary, and sale 7 crosses a month boundary.
"""

import csv
import io
import json
import logging
import re
from collections.abc import Callable
from datetime import date
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from helpers import AdminClient, TillDevice, pin_hash, pull_all, push

from till_server import catalogue, ledger, reports
from till_server.catalogue import Product
from till_server.db import Database

LJUBLJANA = ZoneInfo("Europe/Ljubljana")
WHOLE_RANGE = {"from": "2026-11-01", "to": "2026-12-31"}

Figures = tuple[int, int, int, int]  # balance units, balance cents, cash units, cash cents

BY_DAY: dict[tuple[str, str, str | None], Figures] = {
    ("2026-11-28", "bar", "cola"): (0, 0, 3, 750),
    ("2026-11-28", "kitchen", "chips"): (0, 0, 1, 150),
    ("2026-11-28", "kitchen", "cola"): (2, 500, 1, 250),
    ("2026-11-28", "kitchen", None): (1, 130, 1, 70),
    ("2026-11-30", "kitchen", "cola"): (1, 250, 0, 0),
    ("2026-11-30", "kitchen", None): (2, 200, 0, 0),
    ("2026-12-01", "bar", "cola"): (0, 0, 1, 300),
    ("2026-12-01", "bar", None): (0, 0, 1, 50),
}
BY_WEEK: dict[tuple[str, str, str | None], Figures] = {
    ("2026-11-23", "bar", "cola"): (0, 0, 3, 750),
    ("2026-11-23", "kitchen", "chips"): (0, 0, 1, 150),
    ("2026-11-23", "kitchen", "cola"): (2, 500, 1, 250),
    ("2026-11-23", "kitchen", None): (1, 130, 1, 70),
    ("2026-11-30", "bar", "cola"): (0, 0, 1, 300),
    ("2026-11-30", "bar", None): (0, 0, 1, 50),
    ("2026-11-30", "kitchen", "cola"): (1, 250, 0, 0),
    ("2026-11-30", "kitchen", None): (2, 200, 0, 0),
}
BY_MONTH: dict[tuple[str, str, str | None], Figures] = {
    ("2026-11", "bar", "cola"): (0, 0, 3, 750),
    ("2026-11", "kitchen", "chips"): (0, 0, 1, 150),
    ("2026-11", "kitchen", "cola"): (3, 750, 1, 250),
    ("2026-11", "kitchen", None): (3, 330, 1, 70),
    ("2026-12", "bar", "cola"): (0, 0, 1, 300),
    ("2026-12", "bar", None): (0, 0, 1, 50),
}
TOTALS = {
    "balance_units": 6,
    "balance_cents": 1080,
    "cash_units": 8,
    "cash_cents": 1570,
    "units": 14,
    "revenue_cents": 2650,
}


def at(event: dict[str, Any], created_at: str) -> dict[str, Any]:
    """The event as if the till's clock had shown this UTC time."""
    return {**event, "created_at": created_at}


@pytest.fixture
def sales(
    admin_client: AdminClient, db: Database, make_device: Callable[..., TillDevice]
) -> AdminClient:
    """The sales of the table above, pushed by two tills."""
    kitchen = make_device("till-a", "kitchen")
    bar = make_device("till-b", "bar")
    with db.write() as conn:
        catalogue.create_product(conn, Product(id="cola", name="Cola 0.5 l", price_cents=300))

    k, b = kitchen.events, bar.events
    ana = k.account_created("ana")
    account = ana["account_id"]
    cola = ("cola", "Cola (old label)", 1, 250)
    # The builder numbers events as it makes them, so they are made in push order.
    kitchen_events = [
        ana,
        at(k.sale(None, [(None, "Tip", 1, 70)]), "2026-11-27T23:00:00.000Z"),
        at(
            k.sale(account, [("cola", "Cola", 2, 250), (None, "Custom", 1, 130)]),
            "2026-11-28T12:00:00.000Z",
        ),
        at(k.sale(None, [cola, ("chips", "Chips", 1, 150)]), "2026-11-28T13:00:00.000Z"),
        voided := at(k.sale(account, [("cola", "Cola", 5, 250)]), "2026-11-28T15:00:00.000Z"),
        k.void(voided),
        at(k.sale(account, [cola, (None, "Donation", 2, 100)]), "2026-11-29T23:30:00.000Z"),
    ]
    bar_events = [
        at(b.sale(None, [("cola", "Cola", 3, 250)]), "2026-11-28T14:00:00.000Z"),
        at(
            b.sale(None, [("cola", "Cola", 1, 300), (None, "Custom", 1, 50)]),
            "2026-11-30T23:30:00.000Z",
        ),
    ]
    assert push(admin_client, kitchen, kitchen_events).status_code == 200
    assert push(admin_client, bar, bar_events).status_code == 200
    return admin_client


def sales_json(client: AdminClient, **params: str) -> dict[str, Any]:
    response = client.get("/admin/api/reports/sales", params={**WHOLE_RANGE, **params})
    assert response.status_code == 200
    return response.json()


def figures(rows: list[dict[str, Any]]) -> dict[tuple[str, str, str | None], Figures]:
    table = {
        # `or None`: a CSV has an empty cell where the JSON has null.
        (row["period"], row["location_id"], row["product_id"] or None): (
            int(row["balance_units"]),
            int(row["balance_cents"]),
            int(row["cash_units"]),
            int(row["cash_cents"]),
        )
        for row in rows
    }
    assert len(table) == len(rows), "one row per period, location and product"
    return table


def read_csv(response) -> list[dict[str, str]]:
    assert response.status_code == 200
    assert response.headers["content-type"] == "text/csv; charset=utf-8"
    assert "attachment" in response.headers["content-disposition"]
    return list(csv.DictReader(io.StringIO(response.text)))


def table_cells(html: str) -> list[list[str]]:
    """The text of every table row, cell by cell, tags removed."""
    rows = re.findall(r"<tr[^>]*>(.*?)</tr>", html, flags=re.S)
    return [
        [re.sub(r"<[^>]+>", "", cell).strip() for cell in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row, flags=re.S)]
        for row in rows
    ]


# --- sales -------------------------------------------------------------------


def test_a13_sales_report_excludes_voided_sales_and_matches_hand_computed_totals(sales):
    report = sales_json(sales, group="day")

    assert figures(report["rows"]) == BY_DAY
    assert report["totals"] == TOTALS
    for row in report["rows"]:
        assert row["units"] == row["balance_units"] + row["cash_units"]
        assert row["revenue_cents"] == row["balance_cents"] + row["cash_cents"]
    # With the voided sale counted, kitchen cola on the 28th would be 7 balance units.
    assert sum(row["balance_units"] for row in report["rows"] if row["product_id"] == "cola") == 3


def test_sales_report_groups_by_week_and_month_in_local_time(sales):
    by_week = sales_json(sales, group="week")
    by_month = sales_json(sales, group="month")

    assert figures(by_week["rows"]) == BY_WEEK
    assert figures(by_month["rows"]) == BY_MONTH
    assert by_week["totals"] == by_month["totals"] == TOTALS


def test_sales_report_filters_by_location(sales):
    report = sales_json(sales, location="bar")

    assert figures(report["rows"]) == {key: value for key, value in BY_DAY.items() if key[1] == "bar"}
    assert report["totals"]["revenue_cents"] == 1100
    assert report["location_id"] == "bar"
    assert sales_json(sales, location="attic")["rows"] == []


def test_sales_report_date_range_is_in_local_days_and_includes_both_ends(sales):
    # Sale 1 is at 23:00 UTC on the 27th, which is the 28th in Ljubljana.
    assert sales_json(sales, **{"from": "2026-11-27", "to": "2026-11-27"})["rows"] == []
    # Sale 6 is at 23:30 UTC on the 29th, which is already the 30th.
    one_day = sales_json(sales, **{"from": "2026-11-28", "to": "2026-11-29"})
    assert figures(one_day["rows"]) == {k: v for k, v in BY_DAY.items() if k[0] == "2026-11-28"}
    last_days = sales_json(sales, **{"from": "2026-11-30", "to": "2026-11-30"})
    assert figures(last_days["rows"]) == {k: v for k, v in BY_DAY.items() if k[0] == "2026-11-30"}


def test_sales_report_labels_products_and_locations(sales):
    names = {
        (row["location_id"], row["product_id"]): (row["location_name"], row["product_name"])
        for row in sales_json(sales)["rows"]
    }

    assert names["kitchen", "cola"] == ("Kitchen", "Cola 0.5 l")  # the catalogue name
    assert names["kitchen", "chips"] == ("Kitchen", "Chips")  # copied from the sale item
    assert names["bar", None] == ("Bar", None)  # custom amounts, whatever they were called


def test_sales_report_follows_daylight_saving_time(db: Database, device: TillDevice):
    """Clocks go back on 25 October 2026: that local day starts at 22:00 UTC and lasts 25 hours."""
    builder = device.events
    times = ["2026-10-24T21:59:59.999Z", "2026-10-24T22:00:00.000Z", "2026-10-25T22:59:59.999Z", "2026-10-25T23:00:00.000Z"]
    events = [at(builder.sale(None, [(None, "Custom", 1, 100)]), time) for time in times]
    with db.write() as conn:
        ledger.append_events(conn, device.device_id, events)

    with db.read() as conn:
        report = reports.sales_report(
            conn, tz=LJUBLJANA, week_start=0, first_day=date(2026, 10, 1), last_day=date(2026, 10, 31)
        )
        only_sunday = reports.sales_report(
            conn, tz=LJUBLJANA, week_start=0, first_day=date(2026, 10, 25), last_day=date(2026, 10, 25)
        )

    assert [(row.period, row.units) for row in report.rows] == [
        ("2026-10-24", 1),
        ("2026-10-25", 2),
        ("2026-10-26", 1),
    ]
    assert only_sunday.totals.units == 2


def test_sales_report_uses_the_configured_week_start(sales, db: Database):
    with db.read() as conn:
        report = reports.sales_report(
            conn,
            tz=LJUBLJANA,
            week_start=6,  # Sunday
            first_day=date(2026, 11, 1),
            last_day=date(2026, 12, 31),
            group="week",
        )

    # Saturday the 28th belongs to the week of Sunday the 22nd; the rest to the 29th.
    assert {row.period for row in report.rows} == {"2026-11-22", "2026-11-29"}


def test_sales_csv_json_and_html_agree(sales):
    params = {**WHOLE_RANGE, "group": "week"}
    report = sales.get("/admin/api/reports/sales", params=params).json()
    lines = read_csv(sales.get("/admin/reports/sales.csv", params=params))
    page = sales.get("/admin/reports/sales", params=params)

    assert figures(lines) == figures(report["rows"]) == BY_WEEK
    for line, row in zip(lines, report["rows"], strict=True):
        assert line["product_name"] == (row["product_name"] or "Custom")
        assert line["location_name"] == row["location_name"]
        assert (int(line["units"]), int(line["revenue_cents"])) == (row["units"], row["revenue_cents"])
        assert line["revenue_eur"] == reports.euros(row["revenue_cents"])

    assert page.status_code == 200
    header, *body, footer = table_cells(page.text)
    assert len(header) == 9
    assert body == [
        [
            row["period"],
            row["location_name"],
            row["product_name"] or "Custom",
            str(row["balance_units"]),
            f"{reports.euros(row['balance_cents'])} €",
            str(row["cash_units"]),
            f"{reports.euros(row['cash_cents'])} €",
            str(row["units"]),
            f"{reports.euros(row['revenue_cents'])} €",
        ]
        for row in report["rows"]
    ]
    assert footer == ["Total", "6", "10.80 €", "8", "15.70 €", "14", "26.50 €"]
    # The download links carry the same parameters as the page.
    assert "/admin/reports/sales.csv?from=2026-11-01&amp;to=2026-12-31&amp;group=week" in page.text


def test_sales_csv_has_a_header_row_even_when_empty(admin_client: AdminClient):
    response = admin_client.get("/admin/reports/sales.csv")

    assert read_csv(response) == []
    assert response.text.splitlines() == [
        "period,location_id,location_name,product_id,product_name,balance_units,balance_cents,"
        "cash_units,cash_cents,units,revenue_cents,revenue_eur"
    ]


# --- query parameters --------------------------------------------------------


@pytest.mark.parametrize(
    ("params", "code"),
    [
        ({"from": "28.11.2026"}, "invalid_date"),
        ({"to": "2026-02-30"}, "invalid_date"),
        ({"to": "9999-12-31"}, "invalid_date"),
        ({"from": "2026-12-01", "to": "2026-11-01"}, "from_after_to"),
        ({"group": "year"}, "invalid_group"),
    ],
)
def test_bad_sales_parameters_are_refused(admin_client: AdminClient, params, code):
    as_json = admin_client.get("/admin/api/reports/sales", params=params)
    as_csv = admin_client.get("/admin/reports/sales.csv", params=params)
    as_page = admin_client.get("/admin/reports/sales", params=params)

    assert as_json.status_code == as_csv.status_code == as_page.status_code == 422
    assert as_json.json()["error"] == as_csv.json()["error"] == code
    assert next(iter(params)) in as_json.json()["detail"]
    assert 'class="error"' in as_page.text
    assert "<table" not in as_page.text


def test_bad_topup_dates_are_refused(admin_client: AdminClient):
    params = {"from": "yesterday"}

    assert admin_client.get("/admin/api/reports/topups", params=params).json()["error"] == "invalid_date"
    assert admin_client.get("/admin/reports/topups.csv", params=params).status_code == 422
    assert admin_client.get("/admin/reports/topups", params=params).status_code == 422


def test_reports_default_to_the_last_30_days(admin_client: AdminClient, device: TillDevice):
    sale = device.events.sale(None, [(None, "Custom", 1, 100)])  # created now
    push(admin_client, device, [sale])

    report = admin_client.get("/admin/api/reports/sales").json()

    assert report["totals"]["units"] == 1
    assert (date.fromisoformat(report["to"]) - date.fromisoformat(report["from"])).days == 30
    assert report["group"] == "day"
    assert report["timezone"] == "Europe/Ljubljana"


# --- top-ups -----------------------------------------------------------------


@pytest.fixture
def topups(admin_client: AdminClient, device: TillDevice) -> AdminClient:
    """Three top-ups for ana (one voided) and one for an account nobody created."""
    builder = device.events
    ana = builder.account_created("ana")
    account = ana["account_id"]
    stranger = "01930000-0000-7000-8000-000000000001"
    events = [
        ana,
        at(builder.topup(account, 1000), "2026-11-27T23:30:00.000Z"),
        mistake := at(builder.topup(account, 5000), "2026-11-28T10:00:00.000Z"),
        builder.void(mistake),
        at(builder.topup(account, 2000, "bank", "SI11124-47112"), "2026-11-28T11:00:00.000Z"),
        at(builder.topup(stranger, 700), "2026-11-28T12:00:00.000Z"),
        at(builder.topup(account, 300), "2026-12-01T12:00:00.000Z"),
    ]
    assert push(admin_client, device, events).status_code == 200
    return admin_client


def test_topups_report_lists_each_topup_with_account_method_reference_and_void(topups):
    report = topups.get(
        "/admin/api/reports/topups", params={"from": "2026-11-28", "to": "2026-11-28"}
    ).json()

    listed = [
        (row["date"], row["time"], row["account_name"], row["amount_cents"], row["method"], row["reference"], row["voided"])
        for row in report["rows"]
    ]
    assert listed == [
        ("2026-11-28", "00:30:00", "ana", 1000, "cash", None, False),  # 23:30 UTC the day before
        ("2026-11-28", "11:00:00", "ana", 5000, "cash", None, True),
        ("2026-11-28", "12:00:00", "ana", 2000, "bank", "SI11124-47112", False),
        ("2026-11-28", "13:00:00", None, 700, "cash", None, False),
    ]
    assert report["total_cents"] == 3700  # the voided one does not count
    assert report["rows"][0]["created_at"] == "2026-11-27T23:30:00.000Z"


def test_topups_csv_json_and_html_agree(topups):
    report = topups.get("/admin/api/reports/topups", params=WHOLE_RANGE).json()
    lines = read_csv(topups.get("/admin/reports/topups.csv", params=WHOLE_RANGE))
    page = topups.get("/admin/reports/topups", params=WHOLE_RANGE)

    assert len(report["rows"]) == 5
    for line, row in zip(lines, report["rows"], strict=True):
        assert line["event_id"] == row["event_id"]
        assert line["account_id"] == row["account_id"]
        assert (line["date"], line["time"], line["method"]) == (row["date"], row["time"], row["method"])
        assert line["account_name"] == (row["account_name"] or "Unknown account")
        assert int(line["amount_cents"]) == row["amount_cents"]
        assert line["amount_eur"] == reports.euros(row["amount_cents"])
        assert line["reference"] == (row["reference"] or "")
        assert line["voided"] == ("true" if row["voided"] else "false")

    assert page.status_code == 200
    _header, *body, footer = table_cells(page.text)
    assert body == [
        [
            f"{row['date']} {row['time']}",
            row["account_name"] or "Unknown account",
            f"{reports.euros(row['amount_cents'])} €",
            row["method"].title(),
            row["reference"] or "",
            "Voided" if row["voided"] else "",
        ]
        for row in report["rows"]
    ]
    assert footer[1] == "40.00 €"
    assert page.text.count('<tr class="voided">') == 1


# --- balances ----------------------------------------------------------------


@pytest.fixture
def balances(admin_client: AdminClient, device: TillDevice) -> AdminClient:
    """ana owes 2.50, bor has 10.00 and is inactive, and a missing account has 1.00."""
    builder = device.events
    ana, bor = builder.account_created("ana"), builder.account_created("bor")
    events = [
        ana,
        bor,
        builder.sale(ana["account_id"], [("cola", "Cola", 1, 250)]),
        builder.topup(bor["account_id"], 1000),
        builder.account_updated(bor["account_id"], {"active": False}),
        builder.topup("01930000-0000-7000-8000-000000000001", 100),
    ]
    assert push(admin_client, device, events).status_code == 200
    return admin_client


def test_balances_report_lists_every_account_most_negative_first(balances):
    report = balances.get("/admin/api/reports/balances").json()

    listed = [(row["account_name"], row["balance_cents"], row["active"]) for row in report["rows"]]
    assert listed == [("ana", -250, True), (None, 100, True), ("bor", 1000, False)]
    assert report["total_cents"] == 850


def test_balances_csv_json_and_html_agree(balances):
    report = balances.get("/admin/api/reports/balances").json()
    lines = read_csv(balances.get("/admin/reports/balances.csv"))
    page = balances.get("/admin/reports/balances")

    assert [
        (line["account_id"], line["account_name"], line["active"], line["balance_cents"], line["balance_eur"])
        for line in lines
    ] == [
        (
            row["account_id"],
            row["account_name"] or "Unknown account",
            "true" if row["active"] else "false",
            str(row["balance_cents"]),
            reports.euros(row["balance_cents"]),
        )
        for row in report["rows"]
    ]
    assert [line["balance_eur"] for line in lines] == ["-2.50", "1.00", "10.00"]

    assert page.status_code == 200
    _header, *body, footer = table_cells(page.text)
    assert body == [
        ["ana", "Active", "-2.50 €"],
        ["Unknown account", "Active", "1.00 €"],
        ["bor", "Inactive", "10.00 €"],
    ]
    assert footer == ["Total", "8.50 €"]


def test_euros_formats_cents_without_floating_point():
    assert [reports.euros(cents) for cents in (0, 5, -5, 250, -1250, 123456789)] == [
        "0.00",
        "0.05",
        "-0.05",
        "2.50",
        "-12.50",
        "1234567.89",
    ]


# --- event export ------------------------------------------------------------


def test_events_report_is_the_whole_log_as_ndjson(admin_client: AdminClient, device: TillDevice):
    builder = device.events
    ana = builder.account_created("ana")
    events = [ana, builder.event("mystery", {"anything": ["goes", 1]})]
    events += [builder.topup(ana["account_id"], 100) for _ in range(1200)]  # more than one batch
    assert push(admin_client, device, events[:500]).status_code == 200
    assert push(admin_client, device, events[500:1000]).status_code == 200
    assert push(admin_client, device, events[1000:]).status_code == 200

    response = admin_client.get("/admin/api/reports/events")

    assert response.status_code == 200
    assert response.headers["content-type"] == "application/x-ndjson"
    exported = [json.loads(line) for line in response.text.splitlines()]
    assert [event["server_seq"] for event in exported] == list(range(1, 1203))
    assert exported[1]["payload"] == {"anything": ["goes", 1]}
    assert all("received_at" in event for event in exported)
    for sent, stored in zip(events, exported, strict=True):
        assert sent == {key: stored[key] for key in sent}


def test_a19_no_pin_hash_appears_in_the_event_export_or_in_the_logs(
    admin_client: AdminClient, db: Database, device: TillDevice, caplog: pytest.LogCaptureFixture
):
    caplog.set_level(logging.DEBUG)
    old_hash, new_hash, refused_hash = pin_hash("OLD-PIN"), pin_hash("NEW-PIN"), pin_hash("REFUSED")
    secrets = [old_hash, new_hash, refused_hash]
    secrets += [secret.rsplit("$", 1)[1] for secret in secrets]  # the hash part on its own
    builder = device.events
    ana = builder.account_created("ana")
    account = ana["account_id"]

    assert push(admin_client, device, [ana, builder.pin_set(account, old_hash)]).status_code == 200
    assert push(admin_client, device, [builder.pin_set(account, new_hash)]).status_code == 200
    # Refused batches must not leak either: a sequence gap, then a broken payload.
    gap = {**builder.pin_set(account, refused_hash), "device_seq": 99}
    assert push(admin_client, device, [gap]).status_code == 409
    broken = {**gap, "device_seq": 4, "payload": {"pin_hash": refused_hash, "name": 5}, "amount": 1}
    assert push(admin_client, device, [broken]).status_code == 422

    # The till itself still gets the current hash; the export must not have it.
    pulled = pull_all(admin_client, device)
    assert [event["payload"].get("pin_hash") for event in pulled] == [None, None, new_hash]
    http_export = admin_client.get("/admin/api/reports/events")
    direct_export = list(ledger.export_events(db))

    assert http_export.status_code == 200
    lines = [json.loads(line) for line in http_export.text.splitlines()]
    assert lines == direct_export
    assert [event["type"] for event in lines] == ["account_created", "pin_set", "pin_set"]
    assert [event["payload"] for event in lines[1:]] == [{"pin_hash": None}, {"pin_hash": None}]
    for secret in secrets:
        assert secret not in http_export.text
        assert secret not in json.dumps(direct_export)
        assert secret not in caplog.text
        assert all(secret not in str(record.__dict__) for record in caplog.records)
    # The log was really captured: one line per sync request.
    sync_lines = [record.getMessage() for record in caplog.records if record.name == "till_server.sync"]
    assert len(sync_lines) == 5
    assert "accepted=2" in sync_lines[0] and "returned=3" in sync_lines[4]


# --- access ------------------------------------------------------------------

REPORT_PAGES = [
    "/admin/reports",
    "/admin/reports/sales",
    "/admin/reports/sales.csv",
    "/admin/reports/topups",
    "/admin/reports/topups.csv",
    "/admin/reports/balances",
    "/admin/reports/balances.csv",
]
REPORT_API = [
    "/admin/api/reports/sales",
    "/admin/api/reports/topups",
    "/admin/api/reports/balances",
    "/admin/api/reports/events",
]


@pytest.mark.parametrize("path", REPORT_PAGES)
def test_report_pages_need_the_admin_login(client, admin_client: AdminClient, path: str):
    anonymous = client.get(path, follow_redirects=False)

    assert anonymous.status_code == 303
    assert anonymous.headers["location"] == "/admin/login"
    assert admin_client.get(path).status_code == 200


@pytest.mark.parametrize("path", REPORT_API)
def test_report_api_needs_the_admin_login(client, admin_client: AdminClient, device: TillDevice, path: str):
    anonymous = client.get(path)
    with_device_token = client.get(path, headers=device.headers)

    assert anonymous.status_code == with_device_token.status_code == 401
    assert anonymous.json()["error"] == "unauthorized"
    assert admin_client.get(path).status_code == 200


def test_reports_index_links_to_every_report(admin_client: AdminClient):
    page = admin_client.get("/admin/reports").text

    for path in ("/admin/reports/sales", "/admin/reports/topups", "/admin/reports/balances", "/admin/api/reports/events"):
        assert f'href="{path}"' in page
