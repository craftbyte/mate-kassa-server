"""Settings from the environment, and database start-up."""

import sqlite3
from pathlib import Path

import pytest

from till_server.config import ConfigError, Settings
from till_server.db import Database

REQUIRED = {"TILL_ADMIN_PASSWORD": "pw", "TILL_SESSION_SECRET": "secret"}


def test_defaults():
    settings = Settings.from_env(REQUIRED)
    assert settings.db_path == Path("till-server.db")
    assert (settings.host, settings.port) == ("127.0.0.1", 8000)
    assert settings.timezone == "Europe/Ljubljana"
    assert str(settings.tzinfo) == "Europe/Ljubljana"
    assert settings.week_start == 0


def test_every_variable_is_read():
    settings = Settings.from_env(
        {
            **REQUIRED,
            "TILL_DB_PATH": "/var/lib/till/till.db",
            "TILL_BIND": "10.8.0.1:9000",
            "TILL_TIMEZONE": "Europe/Berlin",
            "TILL_WEEK_START": "Sunday",
        }
    )
    assert settings.db_path == Path("/var/lib/till/till.db")
    assert (settings.host, settings.port) == ("10.8.0.1", 9000)
    assert settings.timezone == "Europe/Berlin"
    assert settings.week_start == 6


@pytest.mark.parametrize(
    ("environ", "variable"),
    [
        ({"TILL_SESSION_SECRET": "secret"}, "TILL_ADMIN_PASSWORD"),
        ({"TILL_ADMIN_PASSWORD": "pw"}, "TILL_SESSION_SECRET"),
        ({**REQUIRED, "TILL_BIND": "localhost"}, "TILL_BIND"),
        ({**REQUIRED, "TILL_TIMEZONE": "Mars/Olympus"}, "TILL_TIMEZONE"),
        ({**REQUIRED, "TILL_WEEK_START": "someday"}, "TILL_WEEK_START"),
    ],
)
def test_bad_configuration_fails_clearly(environ, variable):
    with pytest.raises(ConfigError, match=variable):
        Settings.from_env(environ)


def test_database_uses_wal_and_foreign_keys(db):
    with db.read() as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    with pytest.raises(sqlite3.IntegrityError), db.write() as conn:
        conn.execute(
            "INSERT INTO devices (device_id, device_no, name, location_id) VALUES ('x', 9, 'X', 'nowhere')"
        )


def test_migrations_are_applied_once(tmp_path):
    db = Database(tmp_path / "sub" / "till.db")
    db.migrate()
    db.migrate()
    with db.read() as conn:
        rows = conn.execute("SELECT version, name FROM schema_migrations").fetchall()
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert [tuple(row) for row in rows] == [
        (1, "0001_initial.sql"), (2, "0002_cards.sql"), (3, "0003_card_fido.sql"),
        (4, "0004_card_type.sql"),
    ]
    assert {
        "events", "devices", "locations", "products", "product_barcodes",
        "product_locations", "settings", "accounts", "voided", "cards",
    } <= tables


def test_write_rolls_back_on_error(db):
    with pytest.raises(RuntimeError), db.write() as conn:
        conn.execute("INSERT INTO locations (id, name) VALUES ('bar', 'Bar')")
        raise RuntimeError("boom")
    with db.read() as conn:
        assert conn.execute("SELECT count(*) FROM locations").fetchone()[0] == 0
