"""The till-server CLI commands, each against a temporary database."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from helpers import TillDevice, pin_hash, projection_state, push

from till_server import catalogue, cli
from till_server.db import Database
from till_server.events import uuid7

PIN_A = pin_hash("first")
PIN_B = pin_hash("second")


@pytest.fixture
def db_env(db: Database, monkeypatch: pytest.MonkeyPatch) -> Database:
    """Point the CLI at the app's database, with no admin settings in the environment."""
    monkeypatch.setenv("TILL_DB_PATH", str(db.path))
    monkeypatch.delenv("TILL_ADMIN_PASSWORD", raising=False)
    monkeypatch.delenv("TILL_SESSION_SECRET", raising=False)
    return db


def push_mixed_events(client: TestClient, device: TillDevice) -> None:
    """Accounts, a username clash, two PIN changes, sales, top-ups, voids and an unknown type."""
    build = device.events
    ana, bor, spare = uuid7(), uuid7(), uuid7()
    events = [
        build.account_created("ana", ana),
        build.account_created("bor", bor),
        build.account_created("ana", spare),
        build.account_updated(bor, {"name": "boris", "active": False}),
        build.pin_set(ana, PIN_A),
        build.pin_set(ana, PIN_B),
        build.topup(ana, 2000),
        sale := build.sale(ana, [("cola-05", "Cola 0.5 l", 2, 250), (None, "Custom", 1, 120)]),
        build.sale(None, [("cola-05", "Cola 0.5 l", 1, 250)]),
        build.void(sale),
        build.void(sale),
        build.topup(bor, 1000, method="bank", reference="SI11124-47112"),
        build.adjustment(bor, -300, "moved to ana"),
        build.sale(uuid7(), [("mate", "Mate", 1, 200)]),  # an account nobody created
        build.event("bonus", {"anything": ["goes", 1]}, account_id=ana, amount=100),
        build.void({"id": uuid7(), "account_id": None}),  # its target never arrives
    ]
    assert push(client, device, events).status_code == 200


def test_create_device_prints_a_token_that_authenticates(
    db_env: Database, client: TestClient, capsys: pytest.CaptureFixture[str]
) -> None:
    with db_env.write() as conn:
        catalogue.create_location(conn, "kitchen", "Kitchen")

    cli.main(["create-device", "till-kitchen", "Kitchen till", "kitchen"])

    token = capsys.readouterr().out.strip()
    response = client.get("/v1/device/me", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 200
    assert response.json()["device_id"] == "till-kitchen"
    assert response.json()["location_name"] == "Kitchen"


def test_create_device_explains_a_refusal(db_env: Database, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["create-device", "till-kitchen", "Kitchen till", "nowhere"])

    assert "nowhere" in str(exit_info.value.code)
    assert capsys.readouterr().out == ""
    with db_env.read() as conn:
        assert catalogue.list_devices(conn) == []


def test_create_device_sets_up_a_new_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TILL_DB_PATH", str(tmp_path / "fresh" / "till-server.db"))

    with pytest.raises(SystemExit):  # no location yet, but the schema is there
        cli.main(["create-device", "till-kitchen", "Kitchen till", "kitchen"])

    with Database(tmp_path / "fresh" / "till-server.db").read() as conn:
        assert catalogue.list_locations(conn) == []


def test_rebuild_projections_leaves_identical_rows(
    db_env: Database, client: TestClient, device: TillDevice
) -> None:
    push_mixed_events(client, device)
    before = projection_state(db_env)
    assert before["accounts"] and before["voided"]

    cli.main(["rebuild-projections"])

    assert projection_state(db_env) == before


def test_rebuild_projections_repairs_damaged_rows(
    db_env: Database, client: TestClient, device: TillDevice
) -> None:
    push_mixed_events(client, device)
    before = projection_state(db_env)
    with db_env.write() as conn:
        conn.execute("DELETE FROM voided")
        conn.execute("UPDATE accounts SET balance_cents = balance_cents + 1")

    cli.main(["rebuild-projections"])

    assert projection_state(db_env) == before


def test_export_events_has_no_pin_hash_values(
    db_env: Database, client: TestClient, device: TillDevice, capsys: pytest.CaptureFixture[str]
) -> None:
    push_mixed_events(client, device)

    cli.main(["export-events"])

    output = capsys.readouterr().out
    events = [json.loads(line) for line in output.splitlines()]
    assert [event["server_seq"] for event in events] == list(range(1, 17))
    pin_sets = [event for event in events if event["type"] == "pin_set"]
    assert [event["payload"] for event in pin_sets] == [{"pin_hash": None}, {"pin_hash": None}]
    assert "$argon2id$" not in output
    bonus = next(event for event in events if event["type"] == "bonus")
    assert bonus["payload"] == {"anything": ["goes", 1]}


def test_export_events_writes_the_same_lines_to_a_file(
    db_env: Database,
    client: TestClient,
    device: TillDevice,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    push_mixed_events(client, device)
    cli.main(["export-events"])
    printed = capsys.readouterr().out

    cli.main(["export-events", "--output", str(tmp_path / "events.ndjson")])

    assert capsys.readouterr().out == ""
    assert (tmp_path / "events.ndjson").read_text(encoding="utf-8") == printed


def test_backup_is_a_readable_copy_while_a_connection_is_open(
    db_env: Database, client: TestClient, device: TillDevice, tmp_path: Path
) -> None:
    push_mixed_events(client, device)
    target = tmp_path / "backups" / "copy.db"

    # A reader in the middle of a transaction, as the running server would have.
    with db_env.read() as conn:
        (events,) = conn.execute("SELECT count(*) FROM events").fetchone()
        cli.main(["backup", str(target)])

    assert projection_state(Database(target)) == projection_state(db_env)
    with closing(sqlite3.connect(target)) as copy:
        assert copy.execute("SELECT count(*) FROM events").fetchone() == (events,)
        assert copy.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    assert sorted(path.name for path in target.parent.iterdir()) == ["copy.db"]


def test_backup_does_not_see_an_uncommitted_write(
    db_env: Database, client: TestClient, device: TillDevice, tmp_path: Path
) -> None:
    push_mixed_events(client, device)
    target = tmp_path / "copy.db"

    with db_env.write() as conn:  # the server in the middle of storing a batch
        conn.execute("DELETE FROM events")
        cli.main(["backup", str(target)])
        conn.execute("ROLLBACK")
        conn.execute("BEGIN")

    with Database(target).read() as conn:
        assert conn.execute("SELECT count(*) FROM events").fetchone()[0] == 16


def test_backup_replaces_an_older_backup(db_env: Database, tmp_path: Path) -> None:
    target = tmp_path / "copy.db"
    target.write_text("an older backup")

    cli.main(["backup", str(target)])

    with Database(target).read() as conn:
        assert conn.execute("SELECT count(*) FROM events").fetchone()[0] == 0


def test_backup_refuses_to_overwrite_the_database(db_env: Database) -> None:
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["backup", str(db_env.path)])

    assert "database itself" in str(exit_info.value.code)
    with db_env.read() as conn:
        assert conn.execute("SELECT count(*) FROM events").fetchone()[0] == 0


@pytest.mark.parametrize(
    "argv", [["rebuild-projections"], ["export-events"], ["backup", "copy.db"]]
)
def test_commands_refuse_a_missing_database(
    argv: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TILL_DB_PATH", str(tmp_path / "missing.db"))

    with pytest.raises(SystemExit) as exit_info:
        cli.main(argv)

    assert "no database" in str(exit_info.value.code)
    assert list(tmp_path.iterdir()) == []


def test_serve_still_requires_the_admin_settings(db_env: Database) -> None:
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["serve"])

    assert "TILL_ADMIN_PASSWORD" in str(exit_info.value.code)


def test_serve_runs_one_worker_without_the_access_log(
    db_env: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A uvicorn access line would be a second log line per sync request (spec 5)."""
    monkeypatch.setenv("TILL_ADMIN_PASSWORD", "secret")
    monkeypatch.setenv("TILL_SESSION_SECRET", "secret")
    calls: list[dict] = []
    monkeypatch.setattr(cli.uvicorn, "run", lambda app, **options: calls.append(options))

    cli.main(["serve"])

    assert len(calls) == 1
    assert calls[0]["workers"] == 1
    assert calls[0]["access_log"] is False
