"""Projection rules of spec 2.4. `test_aNN_` is acceptance test NN of spec section 6."""

import itertools
import json
import random
import tempfile

from helpers import (
    EventBuilder,
    apply_in_order,
    load_contract,
    new_database,
    pin_hash,
    projection_state,
    pull_all,
    push,
)
from hypothesis import given, settings
from hypothesis import strategies as st

from till_server import ledger, projections

ACCOUNTS = [f"01930000-0000-7000-8000-00000000a00{n}" for n in (1, 2, 3)]
NAMES = ["ana", "bor", "cene"]


def event_id(n: int) -> str:
    return f"01930001-0000-7000-8000-{n:012d}"


def balance(db, account_id: str) -> int:
    with db.read() as conn:
        return projections.get_account(conn, account_id).balance_cents


# --- acceptance 8: convergence -------------------------------------------------


CARDS = ["0c000000-0000-4000-8000-000000000001", "0c000000-0000-4000-8000-000000000002"]


@st.composite
def event_sets(draw) -> list[dict]:
    """A small event set that provokes every projection rule.

    Ids are dealt out in a random order, so "greatest id" is unrelated to the
    position in the list. Few accounts and names make clashes, competing
    updates and repeated voids likely. Voids may target any event, a void or a
    pin_set included, or one that does not exist.
    """
    count = draw(st.integers(min_value=1, max_value=12))
    ids = draw(st.permutations([event_id(n) for n in range(count)]))
    build = EventBuilder("till-x", "kitchen")
    events = []
    for id in ids:
        account = draw(st.sampled_from(ACCOUNTS))
        kind = draw(
            st.sampled_from(
                [
                    "created", "updated", "pin", "sale", "cash_sale", "topup", "adjustment", "void",
                    "bonus", "card_added", "card_removed",
                ]
            )
        )
        cents = draw(st.integers(min_value=1, max_value=500))
        if kind == "created":
            event = build.account_created(draw(st.sampled_from(NAMES)), account, id=id)
        elif kind == "updated":
            fields = draw(
                st.fixed_dictionaries({}, optional={"name": st.sampled_from(NAMES), "active": st.booleans()})
            )
            event = build.account_updated(account, fields, id=id)
        elif kind == "pin":
            event = build.pin_set(account, draw(st.sampled_from([None, pin_hash(id)])), id=id)
        elif kind == "sale":
            event = build.sale(account, [("cola", "Cola", 1, cents)], id=id)
        elif kind == "cash_sale":
            event = build.sale(None, [("cola", "Cola", 1, cents)], id=id)
        elif kind == "topup":
            event = build.topup(account, cents, id=id)
        elif kind == "adjustment":
            event = build.adjustment(account, draw(st.integers(-500, 500)), id=id)
        elif kind == "void":
            target = draw(st.sampled_from([*ids, event_id(999)]))
            payload = {"target_id": target}
            event = build.event("void", payload, account_id=draw(st.sampled_from([None, account])), id=id)
        elif kind in ("card_added", "card_removed"):
            # Two card ids, so that double adds and removals before the add are likely.
            payload = {"card_id": draw(st.sampled_from(CARDS))}
            if kind == "card_added":
                payload["name"] = draw(st.sampled_from(NAMES))
            event = build.event(kind, payload, account_id=account, id=id)
        else:  # a type the server does not know, moving money
            event = build.event("bonus", {}, account_id=account, amount=cents, id=id)
        events.append(event)
    return events


@given(events=event_sets(), data=st.data())
@settings(max_examples=120, deadline=None)
def test_a08_projections_converge_in_any_order(events, data):
    shuffled = data.draw(st.permutations(events))
    with (
        tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as first_dir,
        tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as second_dir,
    ):
        first = new_database(first_dir)
        second = new_database(second_dir)
        apply_in_order(first, events)
        apply_in_order(second, shuffled)

        state = projection_state(first)
        assert projection_state(second) == state  # balances, names, PIN hashes, voids

        with second.write() as conn:
            projections.rebuild_projections(conn)
        assert projection_state(second) == state


# --- acceptance 9, 10: voids ---------------------------------------------------


def test_a09_two_voids_of_one_sale_reverse_it_once(client, device, db):
    events = device.events
    account = events.account_created("ana")
    account_id = account["account_id"]
    topup = events.topup(account_id, 2000)
    sale = events.sale(account_id, [("cola-05", "Cola", 2, 250)])
    push(client, device, [account, topup, sale])
    assert balance(db, account_id) == 1500

    push(client, device, [events.void(sale)])
    assert balance(db, account_id) == 2000

    push(client, device, [events.void(sale)])
    assert balance(db, account_id) == 2000
    with db.read() as conn:
        assert projections.is_voided(conn, sale["id"])
        assert conn.execute("SELECT count(*) FROM voided").fetchone()[0] == 1


def test_a10_void_before_its_target_takes_effect_when_the_target_arrives(client, make_device, db):
    seller = make_device("till-a")
    voider = make_device("till-b")
    account = seller.events.account_created("ana")
    account_id = account["account_id"]
    topup = seller.events.topup(account_id, 1000)
    sale = seller.events.sale(account_id, [("cola-05", "Cola", 1, 250)])

    push(client, voider, [voider.events.void(sale)])  # the sale is still on till-a
    with db.read() as conn:
        assert not projections.is_voided(conn, sale["id"])
        assert projections.get_account(conn, account_id).balance_cents == 0

    push(client, seller, [account, topup, sale])

    with db.read() as conn:
        assert projections.is_voided(conn, sale["id"])
    assert balance(db, account_id) == 1000


def test_void_of_a_non_voidable_type_is_ignored(client, device, db):
    events = device.events
    account = events.account_created("ana")
    topup = events.topup(account["account_id"], 1000)
    void_of_topup = events.void(topup)
    push(client, device, [account, topup, void_of_topup])
    assert balance(db, account["account_id"]) == 0

    # Voiding the void does not bring the top-up back, and an account cannot be voided.
    push(client, device, [events.void(void_of_topup), events.void(account)])

    assert balance(db, account["account_id"]) == 0
    with db.read() as conn:
        assert [row[0] for row in conn.execute("SELECT target_id FROM voided")] == [topup["id"]]
        assert projections.get_account(conn, account["account_id"]).name == "ana"


# --- acceptance 11: rebuild ----------------------------------------------------


def test_a11_rebuild_reproduces_the_incremental_projections(tmp_path):
    events = load_contract("projection.json")["events"]
    random.Random(11).shuffle(events)
    db = new_database(tmp_path)
    apply_in_order(db, events)
    incremental = projection_state(db)
    assert incremental["accounts"] and incremental["voided"]

    with db.write() as conn:
        projections.rebuild_projections(conn)
    assert projection_state(db) == incremental

    with db.write() as conn:  # a rebuild also repairs projections that went wrong
        conn.execute("DELETE FROM voided")
        conn.execute("UPDATE accounts SET balance_cents = 1, name = 'wrong', pin_hash = 'wrong'")
        conn.execute("DELETE FROM accounts WHERE account_id LIKE '%a003'")
        projections.rebuild_projections(conn)
    assert projection_state(db) == incremental


def test_card_type_is_stored_and_inferred_for_older_events(tmp_path):
    """The carrier is kept from the event, or inferred when the event predates the field."""
    build = EventBuilder("till-x", "kitchen")
    account = build.account_created("ana")
    account_id = account["account_id"]
    cards = {
        "0c000000-0000-4000-8000-00000000d001": {"name": "DESFire"},  # no card_type, v4 id
        "0c000000-0000-4000-8000-00000000d002": {
            "name": "Key", "fido_credential_id": "Y3JlZA", "fido_public_key": "cHVi",
        },  # no card_type, but fido material -> fido
        "00010203-0405-0607-0809-0a0b0c0d0e0f": {"name": "Legacy SwissPass"},  # no card_type, non-v4 id
        # A real MediumID with '4' in the version nibble but a non-RFC-4122 variant ('e'): swisspass.
        "be1044f2-f61c-40d5-eab4-c63ac8d4d816": {"name": "Real SwissPass"},
        "0c000000-0000-4000-8000-00000000d003": {"name": "SwissPass", "card_type": "swisspass"},
        "0c000000-0000-4000-8000-00000000d004": {"name": "Named", "card_type": "desfire"},
    }
    events = [account] + [
        build.event("card_added", {"card_id": card_id, **extra}, account_id=account_id)
        for card_id, extra in cards.items()
    ]
    db = new_database(tmp_path)
    apply_in_order(db, events)
    with db.read() as conn:
        stored = {card.card_id: card.card_type for card in projections.list_cards(conn, account_id)}
    assert stored == {
        "0c000000-0000-4000-8000-00000000d001": "desfire",
        "0c000000-0000-4000-8000-00000000d002": "fido",
        # a non-v4 id with no card_type was dictated by the token: a SwissPass
        "00010203-0405-0607-0809-0a0b0c0d0e0f": "swisspass",
        "be1044f2-f61c-40d5-eab4-c63ac8d4d816": "swisspass",
        "0c000000-0000-4000-8000-00000000d003": "swisspass",
        "0c000000-0000-4000-8000-00000000d004": "desfire",
    }


CARD = "0c000000-0000-4000-8000-0000000000aa"


def _card_after(directory, *events) -> bool:
    """Apply `events` (each a (type, id?) step) for one card and return whether it is removed."""
    build = EventBuilder("till-x", "kitchen")
    account = build.account_created("ana")
    acc = account["account_id"]
    stored = [account]
    for kind, event_id in events:
        payload = {"card_id": CARD} | ({"name": "SwissPass"} if kind == "card_added" else {})
        stored.append(build.event(kind, payload, account_id=acc, id=event_id))
    db = new_database(directory)
    apply_in_order(db, stored)
    with db.read() as conn:
        return projections.list_cards(conn, acc)[0].removed


def test_a_card_added_after_its_removal_is_active_again(tmp_path):
    """Re-adding a deleted card revives it (a SwissPass keeps the same MediumID)."""
    big = lambda n: f"01930001-0000-7000-8000-{n:012d}"  # increasing event ids
    # add -> remove -> add again: the newest event is an add, so the card is active.
    assert not _card_after(tmp_path / "revived",
                           ("card_added", big(1)), ("card_removed", big(2)), ("card_added", big(3)))
    # add -> remove: the newest event is the removal, so the card is removed.
    assert _card_after(tmp_path / "gone", ("card_added", big(1)), ("card_removed", big(2)))
    # A stale or replayed add whose id is below the removal cannot revive the card.
    assert _card_after(tmp_path / "stale",
                       ("card_added", big(2)), ("card_removed", big(3)), ("card_added", big(1)))


def test_a_card_moves_to_the_account_of_its_newest_add(tmp_path):
    """A SwissPass keeps its MediumID, so re-enrolling it elsewhere moves it (last writer wins)."""
    build = EventBuilder("till-x", "kitchen")
    ana, bor = build.account_created("ana"), build.account_created("bor")
    add_ana = build.event("card_added", {"card_id": CARD, "name": "Ana"}, account_id=ana["account_id"])
    add_bor = build.event("card_added", {"card_id": CARD, "name": "Bor"}, account_id=bor["account_id"])
    db = new_database(tmp_path)
    apply_in_order(db, [ana, bor, add_ana, add_bor])  # add_bor has the greater id
    with db.read() as conn:
        moved = projections.list_cards(conn, bor["account_id"])
        assert [(c.name, c.removed) for c in moved] == [("Bor", False)]
        assert projections.list_cards(conn, ana["account_id"]) == []  # no longer ana's


# --- acceptance 16: username clash ---------------------------------------------


def test_a16_same_username_resolves_by_account_id_in_any_arrival_order(tmp_path):
    build = EventBuilder("till-x", "kitchen")
    small, middle, large = ACCOUNTS
    # The account with the greatest account_id is created first and has the
    # smallest event id: neither may decide who keeps the name.
    created = [
        build.account_created("ana", large, id=event_id(1)),
        build.account_created("ana", small, id=event_id(2)),
        build.account_created("ana", middle, id=event_id(3)),
    ]
    for number, order in enumerate(itertools.permutations(created)):
        db = new_database(tmp_path / str(number))
        apply_in_order(db, list(order))
        with db.read() as conn:
            shown = {a.account_id: a.shown_name for a in projections.list_accounts(conn)}
            assert shown == {small: "ana", middle: "ana#2", large: "ana#3"}
            assert projections.get_account(conn, middle).shown_name == "ana#2"
            assert projections.get_account(conn, middle).name == "ana"
            assert projections.find_account_by_name(conn, "ana").account_id == small
            assert projections.find_account_by_name(conn, "ana#3").account_id == large
            assert projections.find_account_by_name(conn, "ana#4") is None


def test_a16_clash_ends_when_an_account_is_renamed(tmp_path):
    build = EventBuilder("till-x", "kitchen")
    small, middle, large = ACCOUNTS
    db = new_database(tmp_path)
    apply_in_order(
        db,
        [
            build.account_created("ana", small),
            build.account_created("ana", middle),
            build.account_created("ana", large),
            build.account_updated(small, {"name": "bor"}),
        ],
    )
    with db.read() as conn:
        shown = {a.account_id: a.shown_name for a in projections.list_accounts(conn)}
    assert shown == {small: "bor", middle: "ana", large: "ana#2"}


# --- names, active flag, missing accounts --------------------------------------


def test_name_and_active_come_from_the_update_with_the_greatest_id(tmp_path):
    build = EventBuilder("till-x", "kitchen")
    account = ACCOUNTS[0]
    events = [
        build.account_updated(account, {"name": "newest"}, id=event_id(30)),
        build.account_updated(account, {"active": False}, id=event_id(20)),
        build.account_updated(account, {"name": "older", "active": True}, id=event_id(10)),
        # Created "after" every update by id, yet an update still beats it.
        build.account_created("created", account, id=event_id(40)),
    ]
    for number, order in enumerate(itertools.permutations(events)):
        db = new_database(tmp_path / str(number))
        apply_in_order(db, list(order))
        with db.read() as conn:
            found = projections.get_account(conn, account)
        assert (found.name, found.active) == ("newest", False)


def test_missing_account_has_a_balance_and_no_name(client, device, db):
    nobody = ACCOUNTS[2]
    push(client, device, [device.events.sale(nobody, [(None, "Custom", 1, 700)])])
    with db.read() as conn:
        account = projections.get_account(conn, nobody)
    assert account.balance_cents == -700
    assert account.name is None and account.shown_name is None  # shown as "Unknown account"
    assert account.active is True
    assert account.has_pin is False


# --- acceptance 17: PIN scrub --------------------------------------------------


def stored_pin_hash(db, event_id: str) -> str | None:
    with db.read() as conn:
        (payload,) = conn.execute("SELECT payload FROM events WHERE id = ?", (event_id,)).fetchone()
    return json.loads(payload)["pin_hash"]


def test_a17_second_pin_set_scrubs_the_first(client, device, db):
    events = device.events
    account = events.account_created("ana")
    account_id = account["account_id"]
    first = events.pin_set(account_id, pin_hash("first"))
    push(client, device, [account, first])
    assert stored_pin_hash(db, first["id"]) == pin_hash("first")
    assert pull_all(client, device)[1]["payload"]["pin_hash"] == pin_hash("first")

    second = events.pin_set(account_id, pin_hash("second"))
    push(client, device, [second])

    assert stored_pin_hash(db, first["id"]) is None
    assert stored_pin_hash(db, second["id"]) == pin_hash("second")
    pulled = {event["id"]: event for event in pull_all(client, device)}
    assert pulled[first["id"]]["payload"] == {"pin_hash": None}
    assert pulled[second["id"]]["payload"] == {"pin_hash": pin_hash("second")}
    with db.read() as conn:
        (current,) = conn.execute(
            "SELECT pin_hash FROM accounts WHERE account_id = ?", (account_id,)
        ).fetchone()
        assert current == pin_hash("second")
        assert projections.get_account(conn, account_id).has_pin is True


def test_a17_older_pin_set_arriving_late_is_scrubbed_on_arrival(tmp_path):
    build = EventBuilder("till-x", "kitchen")
    account = ACCOUNTS[0]
    newer = build.pin_set(account, pin_hash("newer"), id=event_id(2))
    older = {**build.pin_set(account, pin_hash("older"), id=event_id(1)), "payload": {
        "pin_hash": pin_hash("older"), "set_by": "an unknown key that must survive the scrub"}}
    db = new_database(tmp_path)
    apply_in_order(db, [newer, older])

    assert stored_pin_hash(db, older["id"]) is None
    assert stored_pin_hash(db, newer["id"]) == pin_hash("newer")
    with db.read() as conn:
        late = ledger.events_after(conn, 1, 10)[0]
    assert late["payload"] == {"pin_hash": None, "set_by": older["payload"]["set_by"]}


def test_pin_set_with_null_removes_the_pin(client, device, db):
    events = device.events
    account = events.account_created("ana")
    account_id = account["account_id"]
    first = events.pin_set(account_id, pin_hash("first"))
    push(client, device, [account, first, events.pin_set(account_id, None)])
    with db.read() as conn:
        assert projections.get_account(conn, account_id).has_pin is False
    assert stored_pin_hash(db, first["id"]) is None


# --- server-originated events and the export -----------------------------------


def test_server_events_use_the_server_device_and_the_same_insert_path(client, device, db):
    account = device.events.account_created("ana")
    account_id = account["account_id"]
    push(client, device, [account])

    with db.write() as conn:
        topup = ledger.append_server_event(
            conn, type="topup", account_id=account_id, amount=1500,
            payload={"method": "cash", "amount_cents": 1500},
        )
        ledger.append_server_event(
            conn, type="adjustment", account_id=account_id, amount=-200, payload={"note": "fix"}
        )

    assert balance(db, account_id) == 1300
    pulled = pull_all(client, device)[1:]
    assert [(e["device_id"], e["device_seq"], e["location_id"]) for e in pulled] == [
        ("server", 1, None),
        ("server", 2, None),
    ]
    assert pulled[0]["id"] == topup.id
    assert pulled[0]["server_seq"] == 2


def test_server_event_that_breaks_a_structure_rule_is_refused(db):
    with db.write() as conn:
        try:
            ledger.append_server_event(
                conn, type="account_created", account_id=ACCOUNTS[0], payload={"name": "Not Valid"}
            )
        except ledger.RejectedBatch as exc:
            assert exc.code == "invalid_event"
        else:
            raise AssertionError("an invalid username was accepted")
    with db.read() as conn:
        assert ledger.head_server_seq(conn) == 0


def test_export_replaces_every_pin_hash_with_null(client, device, db):
    events = device.events
    account = events.account_created("ana")
    batch = [account, events.pin_set(account["account_id"], pin_hash("secret")),
             events.topup(account["account_id"], 500)]
    push(client, device, batch)

    exported = list(ledger.export_events(db))

    assert [event["server_seq"] for event in exported] == [1, 2, 3]
    assert [event["id"] for event in exported] == [event["id"] for event in batch]
    assert exported[1]["payload"] == {"pin_hash": None}
    assert exported[2]["payload"] == batch[2]["payload"]
    assert all(event["received_at"].endswith("Z") for event in exported)
    assert "argon2id" not in "\n".join(json.dumps(event) for event in exported)
