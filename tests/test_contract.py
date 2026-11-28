"""The server agrees with the fixtures in contract/, which the tills are tested with too."""

import json
import random

import pytest
from helpers import apply_in_order, load_contract, new_database, projection_state

from till_server import catalogue, ledger
from till_server.events import InvalidEvent, validate_event

VALID = load_contract("valid_events.json")["cases"]
INVALID = load_contract("invalid_events.json")["cases"]
PROJECTION = load_contract("projection.json")
KNOWN_TYPES = {
    "account_created", "account_updated", "pin_set", "sale", "topup", "adjustment", "void",
    "card_added", "card_removed",
}


def test_fixtures_cover_every_type_and_have_unique_names():
    assert KNOWN_TYPES <= {case["event"]["type"] for case in VALID}
    assert KNOWN_TYPES <= {case["event"]["type"] for case in INVALID}
    for cases in (VALID, INVALID):
        names = [case["name"] for case in cases]
        assert len(names) == len(set(names))
    assert all(case["reason"] for case in INVALID)


@pytest.mark.parametrize("case", VALID, ids=lambda case: case["name"])
def test_valid_event_is_accepted_and_relayed_unchanged(case, client, make_device):
    event = case["event"]
    assert validate_event(event).model_dump() == event

    if event["device_id"] != "server":  # server events cannot be pushed; validated above
        device = make_device(event["device_id"])
        pushed = {**event, "device_seq": 1}
        response = client.post("/v1/events", json={"events": [pushed]}, headers=device.headers)
        assert response.status_code == 200, response.text
        pulled = client.get("/v1/events", headers=device.headers).json()["events"]
        assert pulled == [{**pushed, "server_seq": 1}]


@pytest.mark.parametrize("case", INVALID, ids=lambda case: case["name"])
def test_invalid_event_is_rejected(case, client, make_device, db):
    event = case["event"]
    with pytest.raises(InvalidEvent):
        validate_event(event)

    if event["device_id"] != "server":
        device = make_device(event["device_id"])
        response = client.post("/v1/events", json={"events": [event]}, headers=device.headers)
        assert response.status_code == 422, case["reason"]
        assert response.json()["error"] == "invalid_event"
        with db.read() as conn:
            assert ledger.head_server_seq(conn) == 0


def check_expected_projection(db) -> None:
    expected = PROJECTION["expected"]
    state = projection_state(db)
    with db.read() as conn:
        pin_hashes = dict(conn.execute("SELECT account_id, pin_hash FROM accounts"))
    accounts = [
        {
            "account_id": account_id,
            "name": name,
            "shown_name": shown_name,
            "active": bool(active),
            "balance_cents": balance_cents,
            "pin_hash": pin_hashes[account_id],
        }
        for account_id, name, shown_name, active, balance_cents, _ in state["accounts"]
    ]
    assert accounts == [
        {key: value for key, value in account.items() if key != "why"}
        for account in expected["accounts"]
    ]
    assert state["voided"] == sorted(expected["voided"])
    assert state["pin_sets"] == expected["stored_pin_hashes"]
    assert state["cards"] == [
        {key: value for key, value in card.items() if key != "why"} for card in expected["cards"]
    ]


def test_projection_fixture_pushed_as_listed(db):
    """The events as each device would deliver them, `server` events included."""
    with db.write() as conn:
        catalogue.create_location(conn, "kitchen", "Kitchen")
        catalogue.create_location(conn, "workshop", "Workshop")
        catalogue.create_device(conn, "till-a", "Till A", "kitchen")
        catalogue.create_device(conn, "till-b", "Till B", "workshop")
    for event in PROJECTION["events"]:
        with db.write() as conn:
            ledger.append_events(conn, event["device_id"], [event])
    check_expected_projection(db)


@pytest.mark.parametrize("seed", range(10))
def test_projection_fixture_in_shuffled_order(seed, tmp_path):
    events = list(PROJECTION["events"])
    random.Random(seed).shuffle(events)
    db = new_database(tmp_path)
    apply_in_order(db, events)
    check_expected_projection(db)


def test_projection_fixture_export_has_no_pin_hash(tmp_path):
    db = new_database(tmp_path)
    apply_in_order(db, PROJECTION["events"])
    exported = "\n".join(json.dumps(event) for event in ledger.export_events(db))
    assert "argon2id" not in exported
    assert exported.count('"pin_hash": null') == len(PROJECTION["expected"]["stored_pin_hashes"])


# --- bank reference (2.6) ------------------------------------------------------
# The server only stores references; tills build them. This small reference
# implementation keeps the vectors that the tills rely on honest.


def check_digit(digits: str) -> int:
    weighted = sum(int(digit) * weight for weight, digit in enumerate(reversed(digits), start=2))
    check = 11 - weighted % 11
    return 0 if check >= 10 else check


def bank_reference(device_no: int, device_seq: int) -> str:
    first, second = str(device_no), str(device_seq)
    return f"SI11{first}{check_digit(first)}-{second}{check_digit(second)}"


def test_bank_reference_vectors():
    vectors = load_contract("bank_reference.json")
    for vector in vectors["check_digits"]:
        assert check_digit(vector["digits"]) == vector["check_digit"], vector
        assert vector["with_check_digit"] == vector["digits"] + str(vector["check_digit"])
        assert len(vector["with_check_digit"]) <= 12
    for vector in vectors["references"]:
        assert bank_reference(vector["device_no"], vector["device_seq"]) == vector["reference"]
    assert bank_reference(12, 4711) == "SI11124-47112"  # the example of spec 2.6
    assert check_digit("123456") == 0


def test_bank_reference_in_the_projection_fixture_matches_its_event():
    """till-a is device_no 1 there, and the bank top-up is its device_seq 8."""
    topup = next(e for e in PROJECTION["events"] if e["payload"].get("method") == "bank")
    assert topup["payload"]["reference"] == bank_reference(1, topup["device_seq"])
