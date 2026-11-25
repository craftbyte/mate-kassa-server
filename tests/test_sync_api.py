"""The sync API of spec 2.5. `test_aNN_` is acceptance test NN of spec section 6."""

import json
import logging
import threading

import pytest
from fastapi.testclient import TestClient
from helpers import pin_hash, pull_all, push

from till_server import catalogue
from till_server.catalogue import Product


def stored_ids(db) -> list[str]:
    with db.read() as conn:
        return [row[0] for row in conn.execute("SELECT id FROM events ORDER BY server_seq")]


def test_healthz_needs_no_token(client):
    response = client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_device_me(client, device, db):
    me = client.get("/v1/device/me", headers=device.headers).json()
    assert me["device_id"] == "till-a"
    assert me["device_no"] == 1
    assert me["location_id"] == "kitchen"
    assert me["location_name"] == "Kitchen"
    assert me["last_device_seq"] == 0
    assert me["head_server_seq"] == 0
    assert me["server_time"].endswith("Z")

    push(client, device, [device.events.event("tick", {}), device.events.event("tick", {})])
    me = client.get("/v1/device/me", headers=device.headers).json()
    assert (me["last_device_seq"], me["head_server_seq"]) == (2, 2)
    with db.read() as conn:
        assert catalogue.list_devices(conn)[0].last_seen_at is not None


def test_device_numbers_count_up_from_1(make_device, db):
    make_device("till-a")
    make_device("till-b", "workshop")
    with db.read() as conn:
        assert [(d.device_id, d.device_no) for d in catalogue.list_devices(conn)] == [
            ("till-a", 1),
            ("till-b", 2),
        ]


def test_missing_or_bad_token_gives_401(client, device):
    for headers in ({}, {"Authorization": "Bearer wrong"}, {"Authorization": device.token}):
        response = client.get("/v1/device/me", headers=headers)
        assert response.status_code == 401
        assert response.json()["error"] == "unauthorized"
        assert "detail" in response.json()


def test_a01_same_batch_twice_is_stored_once(client, device, db):
    account = device.events.account_created("ana")
    batch = [account, device.events.topup(account["account_id"], 1000)]

    first = push(client, device, batch)
    second = push(client, device, batch)

    assert first.status_code == second.status_code == 200
    assert first.json() == second.json() == {"last_device_seq": 2, "head_server_seq": 2}
    assert stored_ids(db) == [event["id"] for event in batch]


def test_a01_overlapping_batch_stores_only_the_new_tail(client, device, db):
    events = [device.events.event("tick", {"n": n}) for n in range(4)]
    assert push(client, device, events[:3]).json()["last_device_seq"] == 3
    assert push(client, device, events[1:]).json() == {"last_device_seq": 4, "head_server_seq": 4}
    assert stored_ids(db) == [event["id"] for event in events]


def test_a02_gap_gives_409_with_expected_and_stores_nothing(client, device, db):
    events = [device.events.event("tick", {"n": n}) for n in range(4)]
    push(client, device, events[:1])

    response = push(client, device, [events[1], events[3]])  # device_seq 2, then 4

    assert response.status_code == 409
    assert response.json()["error"] == "seq_gap"
    assert response.json()["expected"] == 3
    assert "detail" in response.json()
    assert stored_ids(db) == [events[0]["id"]]  # not even the valid device_seq 2
    assert client.get("/v1/device/me", headers=device.headers).json()["last_device_seq"] == 1


def test_a03_new_id_on_a_used_device_seq_gives_409(client, device, db):
    original = device.events.event("tick", {})
    push(client, device, [original])
    impostor = {**device.events.event("tick", {}), "device_seq": original["device_seq"]}

    response = push(client, device, [impostor])

    assert response.status_code == 409
    assert response.json()["error"] == "seq_reused"
    assert stored_ids(db) == [original["id"]]


def test_a04_token_of_device_a_cannot_push_for_device_b(client, make_device, db):
    device_a = make_device("till-a")
    device_b = make_device("till-b")
    own = device_a.events.event("tick", {})
    foreign = device_b.events.event("tick", {})

    response = client.post("/v1/events", json={"events": [own, foreign]}, headers=device_a.headers)

    assert response.status_code == 403
    assert response.json()["error"] == "wrong_device"
    assert stored_ids(db) == []  # the batch's own event is not stored either


def test_a05_unknown_things_are_accepted_and_relayed_unchanged(client, device):
    events = device.events
    nobody = "01930000-0000-7000-8000-00000000beef"  # no account_created anywhere
    batch = [
        events.sale(nobody, [("no-such-product", "Mystery", 2, 199)]),
        events.topup(nobody, 500),
        events.event("door_opened", {"door": "front", "nested": {"list": [1, 2.5, None, True]}}),
        events.event("bonus", {"why": "unknown type"}, account_id=nobody, amount=100),
        {**events.account_created("ana"), "payload": {"name": "ana", "favourite_colour": "green"}},
    ]
    batch[0]["payload"]["tip_cents"] = 5
    batch[0]["payload"]["items"][0]["note"] = "extra cold"

    assert push(client, device, batch).status_code == 200

    pulled = pull_all(client, device)
    assert [event.pop("server_seq") for event in pulled] == [1, 2, 3, 4, 5]
    assert pulled == batch


def test_invalid_event_gives_422_and_stores_nothing(client, device, db):
    good = device.events.event("tick", {})
    bad = device.events.topup("01930000-0000-7000-8000-00000000a001", 500)
    bad["payload"]["amount_cents"] = 0

    response = push(client, device, [good, bad])

    assert response.status_code == 422
    assert response.json()["error"] == "invalid_event"
    assert "events[1]" in response.json()["detail"]
    assert stored_ids(db) == []


def test_at_most_500_events_per_push(client, device, db):
    batch = [device.events.event("tick", {}) for _ in range(501)]
    response = push(client, device, batch)
    assert response.status_code == 413
    assert response.json()["error"] == "batch_too_large"
    assert stored_ids(db) == []
    assert push(client, device, batch[:500]).json()["last_device_seq"] == 500


@pytest.mark.parametrize(
    "change",
    [
        {"payload": {"note": "\ud800"}},
        {"payload": {"\udfff": 1}},
        {"payload": {"deep": [{"name": "a\ud800b"}]}},
        {"location_id": "\ud800"},
        {"type": "\ud800"},
    ],
    ids=["payload value", "payload key", "nested payload", "location_id", "type"],
)
def test_a_lone_surrogate_is_an_invalid_event(client, device, db, change):
    """It is legal as a JSON escape, but cannot be stored or relayed as UTF-8."""
    good = device.events.event("tick", {})
    bad = {**device.events.event("note", {}), **change}
    body = json.dumps({"events": [good, bad]})  # ensure_ascii writes the \uXXXX escape
    assert "\\ud" in body
    response = client.post(
        "/v1/events", content=body, headers={**device.headers, "Content-Type": "application/json"}
    )
    assert response.status_code == 422
    assert response.json()["error"] == "invalid_event"
    assert response.json()["detail"].startswith("events[1]: ")
    assert stored_ids(db) == []


def test_malformed_requests_use_the_sync_error_format(client, device):
    no_events = client.post("/v1/events", json={"evnts": []}, headers=device.headers)
    not_a_list = client.post("/v1/events", json={"events": {}}, headers=device.headers)
    not_json = client.post("/v1/events", content=b"{", headers=device.headers)
    not_utf8 = client.post("/v1/events", content=b"\xff", headers=device.headers)
    too_many = client.get("/v1/events", params={"limit": 1001}, headers=device.headers)
    too_far = client.get("/v1/events", params={"after": 2**63}, headers=device.headers)
    no_route = client.get("/v1/nothing", headers=device.headers)
    for response, status, code in (
        (no_events, 422, "invalid_request"),
        (not_a_list, 422, "invalid_request"),
        (not_json, 422, "invalid_request"),
        (not_utf8, 422, "invalid_request"),
        (too_many, 422, "invalid_request"),
        (too_far, 422, "invalid_request"),
        (no_route, 404, "not_found"),
    ):
        assert response.status_code == status
        assert response.json()["error"] == code
        assert isinstance(response.json()["detail"], str)


def test_a06_pull_pages_through_2500_events(client, make_device):
    device_a = make_device("till-a")
    device_b = make_device("till-b")
    pushed: list[str] = []
    for device, batches in ((device_a, 3), (device_b, 2)):
        for _ in range(batches):
            batch = [device.events.event("tick", {"n": n}) for n in range(500)]
            assert push(client, device, batch).status_code == 200
            pushed += [event["id"] for event in batch]

    pages = []
    after = 0
    while True:
        page = client.get(
            "/v1/events", params={"after": after, "limit": 1000}, headers=device_b.headers
        ).json()
        pages.append(page)
        assert page["head_server_seq"] == 2500
        if not page["has_more"]:
            break
        after = page["events"][-1]["server_seq"]

    assert [len(page["events"]) for page in pages] == [1000, 1000, 500]
    assert [page["has_more"] for page in pages] == [True, True, False]
    pulled = [event for page in pages for event in page["events"]]
    assert [event["server_seq"] for event in pulled] == list(range(1, 2501))
    assert [event["id"] for event in pulled] == pushed  # all devices, the caller's own included


def test_pull_after_the_greatest_possible_server_seq_is_empty(client, device):
    push(client, device, [device.events.event("tick", {})])
    page = client.get("/v1/events", params={"after": 2**63 - 1}, headers=device.headers)
    assert page.status_code == 200
    assert page.json() == {"events": [], "head_server_seq": 1, "has_more": False}


def test_pull_with_an_exact_page_has_no_more(client, device):
    push(client, device, [device.events.event("tick", {}) for _ in range(3)])
    page = client.get("/v1/events", params={"limit": 3}, headers=device.headers).json()
    assert len(page["events"]) == 3
    assert page["has_more"] is False
    empty = client.get("/v1/events", params={"after": 3}, headers=device.headers).json()
    assert empty == {"events": [], "head_server_seq": 3, "has_more": False}


def test_a07_concurrent_pushes_never_make_a_pull_skip(app, make_device):
    """Two tills push while a third client pulls with a cursor, like a till does.

    The puller only ever asks for "after the last server_seq I saw". If an event
    with a smaller server_seq became visible after a greater one was returned,
    the puller would never see it, and the final comparison would fail.
    """
    batches, batch_size = 40, 5
    pushers = [make_device("till-a"), make_device("till-b")]
    puller = make_device("till-c")
    total = len(pushers) * batches * batch_size
    pushing = threading.Event()
    pushing.set()
    errors: list[BaseException] = []
    seen: list[int] = []

    def push_all(device) -> None:
        try:
            client = TestClient(app)
            for _ in range(batches):
                batch = [device.events.event("tick", {}) for _ in range(batch_size)]
                assert push(client, device, batch).status_code == 200
        except BaseException as exc:
            errors.append(exc)

    def pull_until_done() -> None:
        try:
            client = TestClient(app)
            after = 0
            while True:
                was_pushing = pushing.is_set()
                page = client.get(
                    "/v1/events", params={"after": after, "limit": 7}, headers=puller.headers
                ).json()
                for event in page["events"]:
                    seen.append(event["server_seq"])
                    after = event["server_seq"]
                if not was_pushing and not page["events"]:
                    return
        except BaseException as exc:
            errors.append(exc)

    push_threads = [threading.Thread(target=push_all, args=(device,)) for device in pushers]
    pull_thread = threading.Thread(target=pull_until_done)
    for thread in [pull_thread, *push_threads]:
        thread.start()
    for thread in push_threads:
        thread.join()
    pushing.clear()
    pull_thread.join()

    assert errors == []
    assert seen == list(range(1, total + 1))


def test_a12_snapshot_etag_and_new_version_after_a_product_edit(client, device, db):
    with db.write() as conn:
        catalogue.create_product(
            conn, Product(id="cola-05", name="Cola 0.5 l", price_cents=250, barcodes=["5901234123457"])
        )

    first = client.get("/v1/snapshot", headers=device.headers)
    assert first.status_code == 200
    version = first.json()["version"]
    assert first.headers["ETag"] == f'"{version}"'

    unchanged = client.get(
        "/v1/snapshot", headers={**device.headers, "If-None-Match": first.headers["ETag"]}
    )
    assert unchanged.status_code == 304
    assert unchanged.content == b""

    with db.write() as conn:
        catalogue.update_product(conn, Product(id="cola-05", name="Cola 0.5 l", price_cents=270))

    changed = client.get(
        "/v1/snapshot", headers={**device.headers, "If-None-Match": first.headers["ETag"]}
    )
    assert changed.status_code == 200
    assert changed.json()["version"] == version + 1
    assert changed.headers["ETag"] == f'"{version + 1}"'
    assert changed.json()["products"][0]["price_cents"] == 270


def test_snapshot_has_the_shape_of_the_contract(client, device, db):
    with db.write() as conn:
        catalogue.create_product(
            conn,
            Product(
                id="cola-05",
                name="Cola 0.5 l",
                price_cents=250,
                category="Drinks",
                sort=10,
                barcodes=["5901234123457"],
            ),
        )
    body = client.get("/v1/snapshot", headers=device.headers).json()
    assert body == {
        "version": body["version"],
        "locations": [{"id": "kitchen", "name": "Kitchen"}],
        "products": [
            {
                "id": "cola-05",
                "name": "Cola 0.5 l",
                "price_cents": 250,
                "barcodes": ["5901234123457"],
                "category": "Drinks",
                "location_ids": [],
                "active": True,
                "sort": 10,
            }
        ],
        "topup_presets_cents": [500, 1000, 2000, 5000],
        "bank": None,
    }


def test_a15_revoked_device_gets_401_everywhere(client, device, db):
    assert client.get("/v1/device/me", headers=device.headers).status_code == 200
    with db.write() as conn:
        catalogue.revoke_device(conn, device.device_id)

    responses = [
        client.get("/v1/device/me", headers=device.headers),
        push(client, device, [device.events.event("tick", {})]),
        client.get("/v1/events", headers=device.headers),
        client.get("/v1/snapshot", headers=device.headers),
        # The token is judged before the request is: no 422 for a revoked device.
        client.post("/v1/events", content=b"{", headers=device.headers),
        client.post("/v1/events", json={"evnts": []}, headers=device.headers),
        client.post("/v1/events", content=b"{"),
        client.get("/v1/events", params={"after": "x"}, headers=device.headers),
    ]

    assert [response.status_code for response in responses] == [401] * 8
    assert all(response.json()["error"] == "unauthorized" for response in responses)
    assert stored_ids(db) == []


def test_one_log_line_per_sync_request_without_payloads(client, device, caplog):
    secret_hash = pin_hash("never-in-the-log")
    account = device.events.account_created("ana")
    batch = [account, device.events.pin_set(account["account_id"], secret_hash)]

    with caplog.at_level(logging.INFO, logger="till_server.sync"):
        push(client, device, batch)
        client.get("/v1/events", headers=device.headers)
        client.get("/v1/device/me", headers={"Authorization": "Bearer wrong"})

    lines = [record.getMessage() for record in caplog.records if record.name == "till_server.sync"]
    assert len(lines) == 3
    assert "device=till-a" in lines[0] and "accepted=2" in lines[0] and "returned=0" in lines[0]
    assert "device=till-a" in lines[1] and "accepted=0" in lines[1] and "returned=2" in lines[1]
    assert "device=-" in lines[2] and "status=401" in lines[2]
    assert all("duration_ms=" in line for line in lines)
    assert secret_hash not in caplog.text
    assert "argon2id" not in caplog.text
    assert "ana" not in caplog.text
