"""Shared fixtures. Every test gets its own temporary database.

    settings      Settings pointing at a database in tmp_path
    app           the FastAPI app for those settings
    db            the app's Database (use `with db.write() as conn:`)
    client        TestClient, not logged in, with no device token
    make_device   factory: make_device("till-a", "kitchen") -> TillDevice
    device        one ready-made till, "till-a" in "kitchen"
    admin_client  AdminClient, logged in to /admin (use .post_form for forms)
"""

from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from helpers import AdminClient, TillDevice

from till_server import catalogue
from till_server.app import create_app
from till_server.config import Settings
from till_server.db import Database

ADMIN_PASSWORD = "correct horse battery staple"


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        admin_password=ADMIN_PASSWORD,
        session_secret="test-session-secret",
        db_path=tmp_path / "till-server.db",
    )


@pytest.fixture
def app(settings: Settings) -> FastAPI:
    return create_app(settings)


@pytest.fixture
def db(app: FastAPI) -> Database:
    return app.state.db


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def make_device(db: Database) -> Callable[..., TillDevice]:
    """Register a till (and its location, if new) and return its handle."""

    def make(device_id: str = "till-a", location_id: str = "kitchen") -> TillDevice:
        with db.write() as conn:
            if location_id not in {location.id for location in catalogue.list_locations(conn)}:
                catalogue.create_location(conn, location_id, location_id.title())
            token = catalogue.create_device(conn, device_id, device_id, location_id)
        return TillDevice(device_id, location_id, token)

    return make


@pytest.fixture
def device(make_device: Callable[..., TillDevice]) -> TillDevice:
    return make_device()


@pytest.fixture
def admin_client(app: FastAPI) -> Iterator[AdminClient]:
    with AdminClient(app, follow_redirects=False) as test_client:
        test_client.read_csrf_token()
        response = test_client.post_form("/admin/login", {"password": ADMIN_PASSWORD})
        assert response.status_code == 303
        yield test_client
