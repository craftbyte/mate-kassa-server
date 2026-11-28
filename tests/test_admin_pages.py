"""The admin pages: login wall, CSRF, catalogue forms, account actions (acceptance 14 and 18)."""

import dataclasses
import json
import re

import pytest
from conftest import ADMIN_PASSWORD
from helpers import AdminClient, pin_hash, pull_all, push

from till_server import catalogue, projections

PAGES = [
    "/admin/",
    "/admin/products",
    "/admin/products/new",
    "/admin/locations",
    "/admin/devices",
    "/admin/accounts",
    "/admin/settings",
]
FORMS = [
    "/admin/products",
    "/admin/products/cola",
    "/admin/locations",
    "/admin/locations/kitchen",
    "/admin/devices",
    "/admin/devices/till-a/move",
    "/admin/devices/till-a/revoke",
    "/admin/accounts",
    "/admin/accounts/x/rename",
    "/admin/accounts/x/active",
    "/admin/accounts/x/clear-pin",
    "/admin/accounts/x/remove-card",
    "/admin/accounts/x/topup",
    "/admin/accounts/x/adjustment",
    "/admin/accounts/x/void",
    "/admin/settings/bank",
    "/admin/settings/presets",
]


@pytest.fixture
def anonymous(app):
    with AdminClient(app, follow_redirects=False) as client:
        yield client


def create_account(admin_client, name: str) -> str:
    """Create an account through the UI and return its id."""
    response = admin_client.post_form("/admin/accounts", {"name": name})
    assert response.status_code == 303
    return response.headers["location"].rsplit("/", 1)[1]


def account(db, account_id: str) -> projections.Account:
    with db.read() as conn:
        return projections.get_account(conn, account_id)


def server_events(db) -> list[dict]:
    with db.read() as conn:
        rows = conn.execute(
            "SELECT * FROM events WHERE device_id = 'server' ORDER BY device_seq"
        ).fetchall()
    return [{**dict(row), "payload": json.loads(row["payload"])} for row in rows]


def version(db) -> int:
    with db.read() as conn:
        return catalogue.snapshot_version(conn)


# --- login and CSRF ----------------------------------------------------------


@pytest.mark.parametrize("path", PAGES + ["/admin/accounts/x", "/admin/products/cola/edit"])
def test_every_page_needs_a_login(anonymous, path):
    response = anonymous.get(path)
    assert response.status_code == 303
    assert response.headers["location"] == "/admin/login"


@pytest.mark.parametrize("path", FORMS)
def test_every_form_needs_a_login(anonymous, path, db):
    anonymous.read_csrf_token()
    response = anonymous.post_form(path, {"name": "ana", "id": "x"})
    assert response.status_code == 303
    assert response.headers["location"] == "/admin/login"
    assert server_events(db) == []


def test_wrong_password_is_refused(anonymous):
    anonymous.read_csrf_token()
    response = anonymous.post_form("/admin/login", {"password": "not " + ADMIN_PASSWORD})
    assert response.status_code == 401
    assert anonymous.get("/admin/").status_code == 303


@pytest.mark.parametrize("path", FORMS)
def test_every_form_needs_the_csrf_token(admin_client, path, db):
    assert admin_client.post(path, data={"name": "ana", "id": "x"}).status_code == 403
    wrong = admin_client.post(path, data={"name": "ana", "id": "x", "csrf_token": "guess"})
    assert wrong.status_code == 403
    assert server_events(db) == []
    with db.read() as conn:
        assert catalogue.list_locations(conn) == []


@pytest.mark.parametrize("path", PAGES)
def test_every_page_renders(admin_client, device, path):
    response = admin_client.get(path)
    assert response.status_code == 200
    assert "<h1>" in response.text


# --- dashboard ---------------------------------------------------------------


def test_dashboard_shows_devices_and_sales_without_voided_ones(admin_client, client, device):
    ana = device.events.account_created("ana")
    on_balance = device.events.sale(ana["account_id"], [("cola", "Cola", 2, 250)])
    for_cash = device.events.sale(None, [("cola", "Cola", 1, 250)])
    mistake = device.events.sale(None, [("cola", "Cola", 4, 1111)])
    events = [ana, on_balance, for_cash, mistake, device.events.void(mistake)]
    assert push(client, device, events).status_code == 200

    page = admin_client.get("/admin/").text
    assert "till-a" in page and "Kitchen" in page
    assert re.search(r'<td class="num">5</td>', page)  # last device_seq
    cells = re.findall(r'<td class="num">([\d.]+) €</td>', page)
    assert cells == ["5.00", "2.50", "7.50"] * 2  # balance, cash, total; today and this week
    assert "44.44" not in page


def test_dashboard_leaves_out_sales_before_this_week(admin_client, client, device):
    old = device.events.sale(None, [("cola", "Cola", 1, 250)])
    old["created_at"] = "2020-01-01T12:00:00.000Z"
    assert push(client, device, [old]).status_code == 200
    cells = re.findall(r'<td class="num">([\d.]+) €</td>', admin_client.get("/admin/").text)
    assert set(cells) == {"0.00"}


# --- products, locations, settings -------------------------------------------

COLA = {
    "id": "cola-05",
    "name": "Cola 0.5 l",
    "price": "2,50",
    "category": "Drinks",
    "sort": "10",
    "barcodes": "5901234123457\n4000000000001",
    "active": "1",
}


def test_product_create_and_edit_bump_the_snapshot_version(admin_client, db):
    admin_client.post_form("/admin/locations", {"id": "kitchen", "name": "Kitchen"})
    before = version(db)
    created = admin_client.post_form("/admin/products", {**COLA, "location_ids": ["kitchen"]})
    assert created.status_code == 303
    assert version(db) == before + 1
    with db.read() as conn:
        product = catalogue.get_product(conn, "cola-05")
    assert product.price_cents == 250 and product.sort == 10 and product.active
    assert product.barcodes == ["4000000000001", "5901234123457"]
    assert product.location_ids == ["kitchen"]

    form = admin_client.get("/admin/products/cola-05/edit").text
    assert 'value="2.50"' in form and "5901234123457" in form

    # Unticked boxes are simply absent from the form: inactive, sold everywhere.
    edited = admin_client.post_form(
        "/admin/products/cola-05", {"name": "Cola", "price": "3", "sort": "", "barcodes": ""}
    )
    assert edited.status_code == 303
    assert version(db) == before + 2
    with db.read() as conn:
        product = catalogue.get_product(conn, "cola-05")
    assert (product.name, product.price_cents, product.active) == ("Cola", 300, False)
    assert product.barcodes == [] and product.location_ids == []
    assert "inactive" in admin_client.get("/admin/products").text


def test_a_taken_barcode_is_a_form_error(admin_client, db):
    assert admin_client.post_form("/admin/products", COLA).status_code == 303
    before = version(db)
    clash = {**COLA, "id": "fanta", "name": "Fanta", "barcodes": "5901234123457"}
    response = admin_client.post_form("/admin/products", clash)
    assert response.status_code == 400
    assert "already belongs to another product" in response.text
    assert 'value="Fanta"' in response.text  # the form keeps what was typed
    assert version(db) == before
    with db.read() as conn:
        assert catalogue.get_product(conn, "fanta") is None


@pytest.mark.parametrize("price", ["", "abc", "-1", "2.505", "1e3"])
def test_a_bad_price_is_a_form_error(admin_client, db, price):
    response = admin_client.post_form("/admin/products", {**COLA, "price": price})
    assert response.status_code == 400
    assert "Enter an amount in euros" in response.text
    with db.read() as conn:
        assert catalogue.list_products(conn) == []


@pytest.mark.parametrize("sort", ["ten", "1.5", "1000000", "-1000000", "9" * 30])
def test_a_bad_sort_order_is_a_form_error(admin_client, db, sort):
    response = admin_client.post_form("/admin/products", {**COLA, "sort": sort})
    assert response.status_code == 400
    assert "The sort order must be a whole number" in response.text
    with db.read() as conn:
        assert catalogue.list_products(conn) == []


def test_editing_a_missing_product_is_a_404(admin_client):
    assert admin_client.get("/admin/products/nope/edit").status_code == 404
    assert admin_client.post_form("/admin/products/nope", COLA).status_code == 404


def test_location_create_and_rename(admin_client, db):
    assert admin_client.post_form("/admin/locations", {"id": "bar", "name": "Bar"}).status_code == 303
    assert admin_client.post_form("/admin/locations/bar", {"name": "Main bar"}).status_code == 303
    with db.read() as conn:
        assert catalogue.list_locations(conn) == [catalogue.Location("bar", "Main bar")]

    duplicate = admin_client.post_form("/admin/locations", {"id": "bar", "name": "Other"})
    assert duplicate.status_code == 400 and "already in use" in duplicate.text
    bad_id = admin_client.post_form("/admin/locations", {"id": "Not A Slug", "name": "x"})
    assert bad_id.status_code == 400
    assert admin_client.post_form("/admin/locations/bar", {"name": " "}).status_code == 400


BANK = {
    "enabled": "1",
    "recipient_name": "Hackspace",
    "recipient_street": "Ulica 1",
    "recipient_city": "1000 Ljubljana",
    "iban": "si56 1910 0000 0123 438",
    "purpose_code": "othr",
    "purpose_text": "Top-up {name}",
}


def test_settings_store_bank_details_and_presets(admin_client, client, device):
    assert admin_client.post_form("/admin/settings/bank", BANK).status_code == 303
    presets = admin_client.post_form("/admin/settings/presets", {"presets": "5 12,50 20"})
    assert presets.status_code == 303
    snapshot = client.get("/v1/snapshot", headers=device.headers).json()
    assert snapshot["bank"]["iban"] == "SI56191000000123438"
    assert snapshot["bank"]["purpose_code"] == "OTHR"
    assert snapshot["topup_presets_cents"] == [500, 1250, 2000]
    page = admin_client.get("/admin/settings").text
    assert "SI56191000000123438" in page and "5.00 12.50 20.00" in page

    off = admin_client.post_form("/admin/settings/bank", {**BANK, "enabled": ""})
    assert off.status_code == 303
    assert client.get("/v1/snapshot", headers=device.headers).json()["bank"] is None


def test_settings_refuse_a_bad_iban_and_bad_presets(admin_client, db):
    before = version(db)
    typo = admin_client.post_form("/admin/settings/bank", {**BANK, "iban": "SI56191000000123439"})
    assert typo.status_code == 400 and "IBAN is not valid" in typo.text
    assert 'value="Hackspace"' in typo.text
    for presets in ("5 zero", "0", "-5"):
        refused = admin_client.post_form("/admin/settings/presets", {"presets": presets})
        assert refused.status_code == 400
    assert version(db) == before


# --- devices -----------------------------------------------------------------


def test_device_token_is_shown_once_and_authenticates(admin_client, client):
    admin_client.post_form("/admin/locations", {"id": "kitchen", "name": "Kitchen"})
    admin_client.post_form("/admin/locations", {"id": "bar", "name": "Bar"})
    form = {"id": "till-kitchen", "name": "Kitchen till", "location_id": "kitchen"}
    created = admin_client.post_form("/admin/devices", form)
    assert created.status_code == 200
    token = re.search(r'<code class="token">([0-9a-f]{64})</code>', created.text)[1]

    assert token not in admin_client.get("/admin/devices").text
    assert token not in admin_client.get("/admin/").text

    headers = {"Authorization": f"Bearer {token}"}
    me = client.get("/v1/device/me", headers=headers)
    assert me.status_code == 200
    assert (me.json()["device_id"], me.json()["device_no"]) == ("till-kitchen", 1)

    again = admin_client.post_form("/admin/devices", form)
    assert again.status_code == 400 and "already in use" in again.text

    moved = admin_client.post_form("/admin/devices/till-kitchen/move", {"location_id": "bar"})
    assert moved.status_code == 303
    assert client.get("/v1/device/me", headers=headers).json()["location_id"] == "bar"
    nowhere = admin_client.post_form("/admin/devices/till-kitchen/move", {"location_id": "attic"})
    assert nowhere.status_code == 400


def test_revoking_a_device_locks_it_out(admin_client, client, device):
    assert client.get("/v1/device/me", headers=device.headers).status_code == 200
    assert admin_client.post_form("/admin/devices/till-a/revoke").status_code == 303
    assert client.get("/v1/device/me", headers=device.headers).status_code == 401
    assert client.get("/v1/events?after=0", headers=device.headers).status_code == 401
    assert "Revoked" in admin_client.get("/admin/devices").text
    assert admin_client.post_form("/admin/devices/nope/revoke").status_code == 400


# --- accounts ----------------------------------------------------------------


def test_a14_admin_topup_reaches_a_till_as_a_server_event(admin_client, client, device, db):
    ana = device.events.account_created("ana")
    assert push(client, device, [ana]).status_code == 200
    account_id = ana["account_id"]

    form = {"amount": "12,50", "method": "bank", "reference": "SI11124-47112"}
    response = admin_client.post_form(f"/admin/accounts/{account_id}/topup", form)
    assert response.status_code == 303

    pulled = pull_all(client, device)
    topup = pulled[-1]
    assert topup["device_id"] == "server"
    assert topup["device_seq"] == 1
    assert topup["location_id"] is None
    assert (topup["type"], topup["account_id"], topup["amount"]) == ("topup", account_id, 1250)
    assert topup["payload"] == {"method": "bank", "amount_cents": 1250, "reference": "SI11124-47112"}
    assert topup["server_seq"] > pulled[0]["server_seq"]
    assert account(db, account_id).balance_cents == 1250


@pytest.mark.parametrize("amount", ["0", "-5", "", "five"])
def test_a_topup_must_be_greater_than_zero(admin_client, db, amount):
    account_id = create_account(admin_client, "ana")
    form = {"amount": amount, "method": "cash"}
    response = admin_client.post_form(f"/admin/accounts/{account_id}/topup", form)
    assert response.status_code == 400
    assert account(db, account_id).balance_cents == 0
    assert len(server_events(db)) == 1  # only the account_created


def test_a18_clearing_a_pin_writes_a_pin_set_with_null_hash(admin_client, client, device, db):
    ana = device.events.account_created("ana")
    secret = pin_hash("ana-pin")
    assert push(client, device, [ana, device.events.pin_set(ana["account_id"], secret)]).status_code == 200
    account_id = ana["account_id"]

    page = admin_client.get(f"/admin/accounts/{account_id}").text
    assert re.search(r"PIN set</th>\s*<td>yes", page)
    assert "argon2" not in page

    response = admin_client.post_form(f"/admin/accounts/{account_id}/clear-pin")
    assert response.status_code == 303

    (event,) = server_events(db)
    assert (event["type"], event["account_id"], event["amount"]) == ("pin_set", account_id, 0)
    assert event["payload"] == {"pin_hash": None}
    assert pull_all(client, device)[-1]["payload"] == {"pin_hash": None}
    assert not account(db, account_id).has_pin
    page = admin_client.get(f"/admin/accounts/{account_id}").text
    assert re.search(r"PIN set</th>\s*<td>no", page)
    assert "argon2" not in page


def test_admin_removes_a_card_and_tills_learn_it_on_their_next_pull(admin_client, client, device, db):
    account_id = create_account(admin_client, "ana")
    assert "No cards" in admin_client.get(f"/admin/accounts/{account_id}").text
    blue, lost = "5f0c2b6e-8a51-4d0e-9b7a-3c1d2e4f6a80", "5f0c2b6e-8a51-4d0e-9b7a-3c1d2e4f6a81"
    events = [
        device.events.event("card_added", {"card_id": blue, "name": "Blue <card>"}, account_id=account_id),
        device.events.event("card_added", {"card_id": lost, "name": "Lost"}, account_id=account_id),
    ]
    assert push(client, device, events).status_code == 200
    page = admin_client.get(f"/admin/accounts/{account_id}").text
    assert "Blue &lt;card&gt;" in page and "Lost" in page and page.count(">Remove<") == 2

    assert admin_client.post_form(f"/admin/accounts/{account_id}/remove-card", {"card_id": lost}).status_code == 303
    event = server_events(db)[-1]
    assert (event["type"], event["account_id"], event["amount"]) == ("card_removed", account_id, 0)
    assert event["payload"] == {"card_id": lost}
    assert pull_all(client, device)[-1]["payload"] == {"card_id": lost}
    with db.read() as conn:
        assert {card.name: card.removed for card in projections.list_cards(conn, account_id)} == {
            "Blue <card>": False, "Lost": True,
        }
    page = admin_client.get(f"/admin/accounts/{account_id}").text
    assert page.count(">Remove<") == 1 and "Card removed" in page

    before = len(server_events(db))
    again = admin_client.post_form(f"/admin/accounts/{account_id}/remove-card", {"card_id": lost})
    assert again.status_code == 303 and len(server_events(db)) == before  # already removed: no new event
    other = create_account(admin_client, "bor")
    refused = admin_client.post_form(f"/admin/accounts/{other}/remove-card", {"card_id": blue})
    assert refused.status_code == 400 and "does not belong" in refused.text


def test_a_fido_member_key_shows_as_a_key(admin_client, client, device, db):
    account_id = create_account(admin_client, "ana")
    key = "5f0c2b6e-8a51-4d0e-9b7a-3c1d2e4f6a82"
    event = device.events.event(
        "card_added",
        {"card_id": key, "name": "My key", "fido_credential_id": "Y3JlZA",
         "fido_public_key": "cHVibGljLWtleQ"},
        account_id=account_id,
    )
    assert push(client, device, [event]).status_code == 200
    with db.read() as conn:
        (card,) = projections.list_cards(conn, account_id)
    assert card.is_key is True
    assert ">key<" in admin_client.get(f"/admin/accounts/{account_id}").text


def test_rename_to_a_taken_username_is_refused(admin_client, db):
    ana = create_account(admin_client, "ana")
    bor = create_account(admin_client, "bor")

    refused = admin_client.post_form(f"/admin/accounts/{bor}/rename", {"name": "  ANA "})
    assert refused.status_code == 400
    assert "already taken" in refused.text
    assert account(db, bor).name == "bor"
    assert len(server_events(db)) == 2

    assert admin_client.post_form("/admin/accounts", {"name": "Ana"}).status_code == 400

    renamed = admin_client.post_form(f"/admin/accounts/{bor}/rename", {"name": " Črt.2 "})
    assert renamed.status_code == 303
    assert account(db, bor).name == "črt.2"
    event = server_events(db)[-1]
    assert (event["type"], event["payload"]) == ("account_updated", {"name": "črt.2"})
    assert account(db, ana).name == "ana"


@pytest.mark.parametrize("name", ["a", "has space", "x" * 25, "émile", ""])
def test_a_malformed_username_is_refused(admin_client, db, name):
    account_id = create_account(admin_client, "ana")
    response = admin_client.post_form(f"/admin/accounts/{account_id}/rename", {"name": name})
    assert response.status_code == 400
    assert admin_client.post_form("/admin/accounts", {"name": name}).status_code == 400
    assert len(server_events(db)) == 1


def test_the_loser_of_a_username_clash_can_take_a_free_name_but_not_the_clashing_one(
    admin_client, client, make_device, db
):
    till_a, till_b = make_device("till-a"), make_device("till-b")
    first, second = till_a.events.account_created("ana"), till_b.events.account_created("ana")
    assert push(client, till_a, [first]).status_code == 200
    assert push(client, till_b, [second]).status_code == 200
    holder, loser = sorted([first["account_id"], second["account_id"]])

    listing = admin_client.get("/admin/accounts").text
    assert "ana#2" in listing
    assert admin_client.post_form(f"/admin/accounts/{loser}/rename", {"name": "ana"}).status_code == 400
    assert admin_client.post_form(f"/admin/accounts/{loser}/rename", {"name": "ana2"}).status_code == 303
    assert account(db, loser).shown_name == "ana2"
    # Keeping the name one already holds writes nothing.
    count = len(server_events(db))
    assert admin_client.post_form(f"/admin/accounts/{holder}/rename", {"name": "ana"}).status_code == 303
    assert len(server_events(db)) == count


def test_deactivate_and_reactivate(admin_client, db):
    account_id = create_account(admin_client, "ana")
    assert admin_client.post_form(f"/admin/accounts/{account_id}/active", {"active": "0"}).status_code == 303
    assert not account(db, account_id).active
    assert server_events(db)[-1]["payload"] == {"active": False}
    assert "Reactivate" in admin_client.get(f"/admin/accounts/{account_id}").text
    assert admin_client.post_form(f"/admin/accounts/{account_id}/active", {"active": "1"}).status_code == 303
    assert account(db, account_id).active


def test_adjustment_is_signed_and_needs_a_note(admin_client, db):
    account_id = create_account(admin_client, "ana")
    url = f"/admin/accounts/{account_id}/adjustment"
    assert admin_client.post_form(url, {"amount": "-2.50", "note": "moved to bor"}).status_code == 303
    assert account(db, account_id).balance_cents == -250
    event = server_events(db)[-1]
    assert (event["type"], event["amount"], event["payload"]) == (
        "adjustment",
        -250,
        {"note": "moved to bor"},
    )
    assert admin_client.post_form(url, {"amount": "1", "note": "  "}).status_code == 400
    assert admin_client.post_form(url, {"amount": "lots", "note": "x"}).status_code == 400
    assert account(db, account_id).balance_cents == -250


def test_void_from_the_ui_reverses_the_balance(admin_client, client, device, db):
    ana = device.events.account_created("ana")
    sale = device.events.sale(ana["account_id"], [("cola", "Cola", 2, 250)])
    assert push(client, device, [ana, sale]).status_code == 200
    account_id = ana["account_id"]
    assert account(db, account_id).balance_cents == -500
    url = f"/admin/accounts/{account_id}/void"

    page = admin_client.get(f"/admin/accounts/{account_id}").text
    assert f'name="event_id" value="{sale["id"]}"' in page
    assert 'class="voided"' not in page

    assert admin_client.post_form(url, {"event_id": sale["id"]}).status_code == 303
    assert account(db, account_id).balance_cents == 0
    void = pull_all(client, device)[-1]
    assert (void["device_id"], void["type"], void["account_id"]) == ("server", "void", account_id)
    assert void["payload"] == {"target_id": sale["id"]}

    page = admin_client.get(f"/admin/accounts/{account_id}").text
    assert 'class="voided"' in page
    assert f'value="{sale["id"]}"' not in page  # no second void button

    count = len(server_events(db))
    assert admin_client.post_form(url, {"event_id": sale["id"]}).status_code == 400  # already voided
    assert admin_client.post_form(url, {"event_id": ana["id"]}).status_code == 400  # not voidable
    assert admin_client.post_form(url, {"event_id": "nonsense"}).status_code == 400
    assert len(server_events(db)) == count


@pytest.mark.parametrize(
    ("created_at", "timezone", "shown"),
    [
        ("9999-12-31T23:30:00.000Z", "Europe/Ljubljana", "9999-12-31 23:30 UTC"),
        ("0001-01-01T00:00:00.000Z", "America/New_York", "0001-01-01 00:00 UTC"),
    ],
)
def test_an_event_from_a_wild_clock_does_not_break_the_account_page(
    admin_client, client, device, app, created_at, timezone, shown
):
    """Such a moment has no local time in that zone; the row shows UTC instead."""
    app.state.settings = dataclasses.replace(app.state.settings, timezone=timezone)
    account_id = create_account(admin_client, "ana")
    topup = {**device.events.topup(account_id, 500), "created_at": created_at}
    assert push(client, device, [topup]).status_code == 200

    page = admin_client.get(f"/admin/accounts/{account_id}")

    assert page.status_code == 200
    assert shown in page.text


def test_an_event_of_another_account_cannot_be_voided_here(admin_client, db):
    ana, bor = create_account(admin_client, "ana"), create_account(admin_client, "bor")
    admin_client.post_form(f"/admin/accounts/{ana}/topup", {"amount": "5", "method": "cash"})
    topup_id = server_events(db)[-1]["id"]
    response = admin_client.post_form(f"/admin/accounts/{bor}/void", {"event_id": topup_id})
    assert response.status_code == 400
    assert account(db, ana).balance_cents == 500


def test_account_list_searches_sorts_and_names_unknown_accounts(admin_client, client, device):
    ana, bor = device.events.account_created("ana"), device.events.account_created("bor")
    ghost = device.events.topup("01900000-0000-7000-8000-000000000001", 100)
    rich = device.events.topup(ana["account_id"], 700)
    poor = device.events.sale(bor["account_id"], [(None, "Custom", 1, 300)])
    events = [ana, bor, ghost, rich, poor]
    assert push(client, device, events).status_code == 200

    def names(query: str) -> list[str]:
        page = admin_client.get(f"/admin/accounts{query}").text
        return re.findall(r'<td><a href="/admin/accounts/[^"]+">([^<]+)</a>', page)

    assert names("") == ["bor", "Unknown account", "ana"]  # most negative first
    assert names("?sort=-balance") == ["ana", "Unknown account", "bor"]
    assert names("?sort=name") == ["ana", "bor", "Unknown account"]
    assert names("?q=AN") == ["ana"]
    assert names("?q=zzz") == []

    detail = admin_client.get(f"/admin/accounts/{ghost['account_id']}")
    assert detail.status_code == 200 and "Unknown account" in detail.text
    assert admin_client.get("/admin/accounts/nope").status_code == 404
    assert admin_client.post_form("/admin/accounts/nope/topup", {"amount": "1"}).status_code == 404
