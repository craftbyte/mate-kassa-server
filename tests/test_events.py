"""Ids, timestamps and the corners of validation that the contract fixtures do not show."""

import json
import re

import pytest
from helpers import EventBuilder, pin_hash

from till_server import events
from till_server.events import InvalidEvent, parse_envelope, validate_event


def test_uuid7_is_valid_and_rises():
    ids = [events.uuid7() for _ in range(1000)]
    assert all(re.match(events.UUID7_PATTERN, id) for id in ids)
    assert ids == sorted(ids)
    assert len(set(ids)) == len(ids)


def test_local_uuid7_is_valid_and_rises():
    """The fallback for Python 3.12 and 3.13, which have no uuid.uuid7."""
    ids = [str(events._uuid7_local()) for _ in range(1000)]
    assert all(re.match(events.UUID7_PATTERN, id) for id in ids)
    assert ids == sorted(ids)
    assert len(set(ids)) == len(ids)


def test_utc_now_has_the_contract_format():
    assert re.match(events.TIMESTAMP_PATTERN, events.utc_now())
    parse_envelope(EventBuilder("till-a", None).event("tick", {}))  # and validates as created_at


def test_the_published_patterns_match_ascii_digits_only():
    """`\\d` would also match digits of other scripts in pydantic's regex engine."""
    assert "\\d" not in events.TIMESTAMP_PATTERN + events.PIN_HASH_PATTERN
    build = EventBuilder("till-a", "kitchen")
    fullwidth_year = {**build.event("tick", {}), "created_at": "２０２６-11-25T10:00:00.000Z"}
    arabic_passes = pin_hash("x").replace("t=3", "t=٣")
    for raw in (fullwidth_year, build.pin_set("01930000-0000-7000-8000-00000000a001", arabic_passes)):
        with pytest.raises(InvalidEvent):
            validate_event(raw)


def test_non_objects_are_invalid_events():
    for raw in (None, "event", 5, ["id"]):
        with pytest.raises(InvalidEvent):
            validate_event(raw)


def test_error_messages_name_the_field_but_never_quote_the_value():
    build = EventBuilder("till-a", "kitchen")
    secret = pin_hash("secret").replace("argon2id", "argon2d")
    with pytest.raises(InvalidEvent) as error:
        validate_event(build.pin_set("01930000-0000-7000-8000-00000000a001", secret))
    assert str(error.value).startswith("payload.pin_hash:")
    assert secret not in str(error.value)
    assert "argon2d" not in str(error.value)


def test_event_repr_leaves_the_payload_out():
    build = EventBuilder("till-a", "kitchen")
    event = validate_event(build.pin_set("01930000-0000-7000-8000-00000000a001", pin_hash("x")))
    assert "argon2id" not in repr(event)
    assert "argon2id" not in str(event)


def test_nan_in_an_unknown_payload_is_rejected(client, device):
    """Python's JSON parser lets NaN in; stored, it would break every later pull."""
    event = device.events.event("reading", {})
    body = json.dumps({"events": [event]}).replace('"payload": {}', '"payload": {"value": NaN}')
    assert "NaN" in body
    response = client.post(
        "/v1/events", content=body, headers={**device.headers, "Content-Type": "application/json"}
    )
    assert response.status_code == 422
    assert response.json()["error"] == "invalid_event"


def test_a_payload_at_the_nesting_limit_is_stored_and_pulled(client, device):
    """One level more is in the contract fixtures; far deeper, no pull could be written."""
    payload = {"value": 1}
    for _ in range(events.MAX_PAYLOAD_DEPTH - 1):
        payload = {"inner": payload}
    assert not events._nested_deeper_than(payload, events.MAX_PAYLOAD_DEPTH)
    assert events._nested_deeper_than(payload, events.MAX_PAYLOAD_DEPTH - 1)

    pushed = client.post(
        "/v1/events", json={"events": [device.events.event("reading", payload)]}, headers=device.headers
    )
    assert pushed.status_code == 200
    pulled = client.get("/v1/events", headers=device.headers)
    assert pulled.status_code == 200
    assert pulled.json()["events"][0]["payload"] == payload
