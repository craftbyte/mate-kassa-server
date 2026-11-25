"""Admin login, the session cookie, require_admin and CSRF protection."""

import pytest
from conftest import ADMIN_PASSWORD
from fastapi import APIRouter, Depends
from helpers import AdminClient

from till_server.admin import require_admin, verify_csrf


@pytest.fixture
def app(app):
    """The app plus a protected page, a protected API route and a protected form."""
    router = APIRouter(prefix="/admin", dependencies=[Depends(require_admin), Depends(verify_csrf)])

    @router.get("/probe")
    def page() -> dict[str, str]:
        return {"page": "ok"}

    @router.get("/api/probe")
    def api() -> dict[str, str]:
        return {"api": "ok"}

    @router.post("/probe")
    def form() -> dict[str, str]:
        return {"form": "ok"}

    app.include_router(router)
    return app


@pytest.fixture
def anonymous(app):
    with AdminClient(app, follow_redirects=False) as client:
        yield client


def test_pages_redirect_to_login_and_api_gets_401(anonymous):
    page = anonymous.get("/admin/probe")
    assert page.status_code == 303
    assert page.headers["location"] == "/admin/login"

    api = anonymous.get("/admin/api/probe")
    assert api.status_code == 401
    assert api.json()["error"] == "unauthorized"

    assert anonymous.post("/admin/probe").status_code == 303


def test_login_page_shows_the_form_and_the_stylesheet_is_served(anonymous):
    page = anonymous.get("/admin/login")
    assert page.status_code == 200
    assert 'name="password"' in page.text and 'name="csrf_token"' in page.text
    assert "Dashboard" not in page.text  # no navigation before login
    css = anonymous.get("/admin/static/admin.css")
    assert css.status_code == 200 and "text/css" in css.headers["content-type"]


def test_wrong_password_is_refused(anonymous):
    anonymous.read_csrf_token()
    response = anonymous.post_form("/admin/login", {"password": ADMIN_PASSWORD + "x"})
    assert response.status_code == 401
    assert "Wrong password" in response.text
    assert anonymous.get("/admin/probe").status_code == 303


def test_login_needs_the_csrf_token(anonymous):
    anonymous.get("/admin/login")
    response = anonymous.post("/admin/login", data={"password": ADMIN_PASSWORD})
    assert response.status_code == 403
    assert anonymous.get("/admin/probe").status_code == 303


def test_login_opens_pages_and_api(admin_client):
    assert admin_client.get("/admin/probe").json() == {"page": "ok"}
    assert admin_client.get("/admin/api/probe").json() == {"api": "ok"}
    page = admin_client.get("/admin/login").text
    for label in ("Dashboard", "Products", "Locations", "Devices", "Accounts", "Reports", "Settings"):
        assert label in page


def test_session_cookie_is_signed_and_scoped_to_admin(admin_client, app):
    cookie = next(c for c in admin_client.cookies.jar if c.name == "till_admin")
    assert cookie.path == "/admin"

    forged = AdminClient(app, follow_redirects=False)
    forged.cookies.set("till_admin", "eyJhZG1pbiI6IHRydWV9.forged.signature", path="/admin")
    assert forged.get("/admin/probe").status_code == 303


def test_post_forms_need_the_csrf_token(admin_client):
    assert admin_client.post("/admin/probe").status_code == 403
    assert admin_client.post("/admin/probe", data={"csrf_token": "guess"}).status_code == 403
    assert admin_client.post_form("/admin/probe").json() == {"form": "ok"}
    by_header = admin_client.post("/admin/probe", headers={"X-CSRF-Token": admin_client.csrf_token})
    assert by_header.json() == {"form": "ok"}


def test_logout_ends_the_session(admin_client):
    response = admin_client.post_form("/admin/logout")
    assert response.status_code == 303
    assert response.headers["location"] == "/admin/login"
    assert admin_client.get("/admin/probe").status_code == 303
