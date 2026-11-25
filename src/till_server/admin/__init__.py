"""Admin UI plumbing: the login session, CSRF protection and the templates.

One admin password protects everything under /admin. After login the browser
holds a cookie signed with TILL_SESSION_SECRET. Page modules build on this:

    router = APIRouter(prefix="/admin",
                       dependencies=[Depends(require_admin), Depends(verify_csrf)])

    @router.get("/things")
    def things(request: Request):
        return templates.TemplateResponse(request, "things.html", {"nav": "things"})

and every POST form contains `{{ csrf_input(request) }}`.
"""

import hmac
import secrets
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, FastAPI, Form, HTTPException, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markupsafe import Markup
from starlette.middleware.sessions import SessionMiddleware

from till_server.config import Settings

_PACKAGE_DIR = Path(__file__).resolve().parent.parent
SESSION_COOKIE = "till_admin"
SESSION_MAX_AGE_SECONDS = 7 * 24 * 3600
CSRF_FIELD = "csrf_token"
CSRF_HEADER = "X-CSRF-Token"
LOGIN_PATH = "/admin/login"
HOME_PATH = "/admin/"

templates = Jinja2Templates(directory=_PACKAGE_DIR / "templates")


class AdminLoginRequired(Exception):
    """Raised by `require_admin`; answered with a redirect or a 401."""


def require_admin(request: Request) -> None:
    """Dependency for everything behind the login.

    Without a session, pages redirect to /admin/login and /admin/api/... gets
    a 401 with a JSON body.
    """
    if not request.session.get("admin"):
        raise AdminLoginRequired


def csrf_token(request: Request) -> str:
    """The session's CSRF token, created on first use."""
    token = request.session.get("csrf")
    if token is None:
        token = request.session["csrf"] = secrets.token_urlsafe(32)
    return token


def csrf_input(request: Request) -> Markup:
    """The hidden form field that carries the CSRF token. Use it in every POST form."""
    return Markup('<input type="hidden" name="{}" value="{}">').format(
        CSRF_FIELD, csrf_token(request)
    )


async def verify_csrf(request: Request) -> None:
    """Dependency: a request that changes something must carry the session's token.

    The token is read from the `csrf_token` form field or the `X-CSRF-Token`
    header. GET, HEAD and OPTIONS pass unchecked, so they must never change state.
    """
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return
    sent = request.headers.get(CSRF_HEADER)
    if sent is None:
        sent = (await request.form()).get(CSRF_FIELD)
    expected = request.session.get("csrf")
    if not isinstance(sent, str) or expected is None or not _equal(sent, expected):
        raise HTTPException(status_code=403, detail="missing or wrong CSRF token")


def _equal(left: str, right: str) -> bool:
    """Compare in constant time, so a response time tells nothing about the secret."""
    return hmac.compare_digest(left.encode(), right.encode())


templates.env.globals["csrf_input"] = csrf_input

router = APIRouter(prefix="/admin", dependencies=[Depends(verify_csrf)])


@router.get("/login")
def login_page(request: Request) -> Response:
    return templates.TemplateResponse(request, "login.html", {"failed": False})


@router.post("/login")
def login(request: Request, password: Annotated[str, Form()]) -> Response:
    settings: Settings = request.app.state.settings
    if not _equal(password, settings.admin_password):
        return templates.TemplateResponse(request, "login.html", {"failed": True}, status_code=401)
    request.session["admin"] = True
    return RedirectResponse(HOME_PATH, status_code=303)


@router.post("/logout")
def logout(request: Request) -> Response:
    request.session.clear()
    return RedirectResponse(LOGIN_PATH, status_code=303)


async def _login_required(request: Request, exc: AdminLoginRequired) -> Response:
    if request.url.path.startswith("/admin/api/"):
        body = {"error": "unauthorized", "detail": "admin login required"}
        return JSONResponse(body, status_code=401)
    return RedirectResponse(LOGIN_PATH, status_code=303)


def install(app: FastAPI, settings: Settings) -> None:
    """Add the session cookie, the login pages and the static files to the app."""
    app.add_middleware(
        SessionMiddleware,
        secret_key=settings.session_secret,
        session_cookie=SESSION_COOKIE,
        max_age=SESSION_MAX_AGE_SECONDS,
        path="/admin",
        same_site="strict",
    )
    app.add_exception_handler(AdminLoginRequired, _login_required)
    app.mount("/admin/static", StaticFiles(directory=_PACKAGE_DIR / "static"), name="static")
    app.include_router(router)
