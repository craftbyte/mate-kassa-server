"""Admin pages: dashboard, products, locations, devices, settings.

The account pages live in `admin/accounts.py` and are attached at the bottom.
Every page is a plain form: a refused POST renders the page again with an
error code and status 400, an accepted one redirects (303) back to the page.
"""

import re
import sqlite3
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request, Response
from fastapi.responses import RedirectResponse

from till_server import catalogue
from till_server.admin import accounts, require_admin, verify_csrf
from till_server.admin.forms import FormError, euros, parse_euros, render
from till_server.catalogue import BankSettings, CatalogueError, Product
from till_server.config import Settings
from till_server.db import Database

router = APIRouter(prefix="/admin", dependencies=[Depends(require_admin), Depends(verify_csrf)])

Text = Annotated[str, Form()]  # every text field defaults to "", so an empty form still parses


def _db(request: Request) -> Database:
    return request.app.state.db


def _redirect(path: str) -> Response:
    return RedirectResponse(path, status_code=303)


# --- dashboard ---------------------------------------------------------------


@dataclass(frozen=True)
class SalesTotals:
    """Non-voided sales of one period, in cents."""

    count: int = 0
    balance_cents: int = 0
    cash_cents: int = 0

    @property
    def total_cents(self) -> int:
        return self.balance_cents + self.cash_cents


def _sales_totals(conn: sqlite3.Connection, start: datetime, end: datetime) -> SalesTotals:
    """Sum the sales whose origin `created_at` falls in [start, end)."""
    rows = conn.execute(
        "SELECT json_extract(payload, '$.payment') AS payment, count(*) AS count, "
        "coalesce(sum(json_extract(payload, '$.total_cents')), 0) AS cents "
        "FROM events WHERE type = 'sale' AND created_at >= ? AND created_at < ? "
        "AND id NOT IN (SELECT target_id FROM voided) GROUP BY payment",
        (_utc_text(start), _utc_text(end)),
    ).fetchall()
    cents = {row["payment"]: row["cents"] for row in rows}
    return SalesTotals(
        count=sum(row["count"] for row in rows),
        balance_cents=cents.get("balance", 0),
        cash_cents=cents.get("cash", 0),
    )


def _utc_text(moment: datetime) -> str:
    """In the stored `created_at` format, so plain string comparison orders by time."""
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")


@router.get("/")
def dashboard(request: Request) -> Response:
    settings: Settings = request.app.state.settings
    today = datetime.now(settings.tzinfo).date()
    week_start = today - timedelta(days=(today.weekday() - settings.week_start) % 7)

    def midnight(day: date) -> datetime:
        return datetime.combine(day, time.min, tzinfo=settings.tzinfo)

    tomorrow = midnight(today + timedelta(days=1))
    with _db(request).read() as conn:
        context = {
            "nav": "dashboard",
            "devices": catalogue.list_devices(conn),
            "today": _sales_totals(conn, midnight(today), tomorrow),
            "week": _sales_totals(conn, midnight(week_start), tomorrow),
            "week_start": week_start,
        }
    return render(request, "dashboard.html", context)


# --- products ----------------------------------------------------------------


MAX_SORT = 999_999  # far beyond any real list, and safely inside SQLite's integers


@dataclass(frozen=True)
class ProductForm:
    """The product form as typed, so a refused form can be shown again unchanged."""

    name: str = ""
    price: str = ""
    category: str = ""
    sort: str = "0"
    barcodes: str = ""  # one per line
    location_ids: tuple[str, ...] = ()
    active: bool = True

    @classmethod
    def of(cls, product: Product) -> "ProductForm":
        return cls(
            name=product.name,
            price=euros(product.price_cents),
            category=product.category,
            sort=str(product.sort),
            barcodes="\n".join(product.barcodes),
            location_ids=tuple(product.location_ids),
            active=product.active,
        )

    def to_product(self, product_id: str) -> Product:
        try:
            sort = int(self.sort.strip() or "0")
        except ValueError:
            raise FormError("invalid_number") from None
        if abs(sort) > MAX_SORT:
            raise FormError("invalid_number")
        return Product(
            id=product_id,
            name=self.name,
            price_cents=parse_euros(self.price),
            category=self.category,
            sort=sort,
            active=self.active,
            barcodes=self.barcodes.split(),
            location_ids=list(self.location_ids),
        )


def _product_form(
    location_ids: Annotated[list[str], Form(default_factory=list)],
    name: Text = "",
    price: Text = "",
    category: Text = "",
    sort: Text = "",
    barcodes: Text = "",
    active: Text = "",
) -> ProductForm:
    return ProductForm(name, price, category, sort, barcodes, tuple(location_ids), bool(active))


def _product_page(
    request: Request,
    product_id: str | None,
    form: ProductForm,
    error: str | None = None,
    entered_id: str = "",
) -> Response:
    """The create form (`product_id` None, the id still to be chosen) or the edit form."""
    with _db(request).read() as conn:
        locations = catalogue.list_locations(conn)
    context = {
        "nav": "products",
        "product_id": product_id,
        "entered_id": entered_id,
        "form": form,
        "locations": locations,
        "error": error,
    }
    return render(request, "product_form.html", context, status=400 if error else 200)


@router.get("/products")
def products(request: Request) -> Response:
    with _db(request).read() as conn:
        context = {
            "nav": "products",
            "products": catalogue.list_products(conn),
            "location_names": {loc.id: loc.name for loc in catalogue.list_locations(conn)},
        }
    return render(request, "products.html", context)


@router.get("/products/new")
def new_product(request: Request) -> Response:
    return _product_page(request, None, ProductForm())


@router.post("/products")
def create_product(
    request: Request, form: Annotated[ProductForm, Depends(_product_form)], id: Text = ""
) -> Response:
    try:
        product = form.to_product(id.strip())
        with _db(request).write() as conn:
            catalogue.create_product(conn, product)
    except (FormError, CatalogueError) as exc:
        return _product_page(request, None, form, exc.code, entered_id=id)
    return _redirect("/admin/products")


@router.get("/products/{product_id}/edit")
def edit_product(request: Request, product_id: str) -> Response:
    with _db(request).read() as conn:
        product = catalogue.get_product(conn, product_id)
    if product is None:
        raise HTTPException(status_code=404)
    return _product_page(request, product_id, ProductForm.of(product))


@router.post("/products/{product_id}")
def update_product(
    request: Request, product_id: str, form: Annotated[ProductForm, Depends(_product_form)]
) -> Response:
    try:
        product = form.to_product(product_id)
        with _db(request).write() as conn:
            catalogue.update_product(conn, product)
    except CatalogueError as exc:
        if exc.code == "unknown_product":
            raise HTTPException(status_code=404) from None
        return _product_page(request, product_id, form, exc.code)
    except FormError as exc:
        return _product_page(request, product_id, form, exc.code)
    return _redirect("/admin/products")


# --- locations ---------------------------------------------------------------


def _locations_page(request: Request, error: str | None = None) -> Response:
    with _db(request).read() as conn:
        context = {"nav": "locations", "locations": catalogue.list_locations(conn), "error": error}
    return render(request, "locations.html", context, status=400 if error else 200)


@router.get("/locations")
def locations(request: Request) -> Response:
    return _locations_page(request)


@router.post("/locations")
def create_location(request: Request, id: Text = "", name: Text = "") -> Response:
    try:
        with _db(request).write() as conn:
            catalogue.create_location(conn, id.strip(), name)
    except CatalogueError as exc:
        return _locations_page(request, exc.code)
    return _redirect("/admin/locations")


@router.post("/locations/{location_id}")
def rename_location(request: Request, location_id: str, name: Text = "") -> Response:
    try:
        with _db(request).write() as conn:
            catalogue.rename_location(conn, location_id, name)
    except CatalogueError as exc:
        return _locations_page(request, exc.code)
    return _redirect("/admin/locations")


# --- devices -----------------------------------------------------------------


def _devices_page(
    request: Request,
    error: str | None = None,
    new_device_id: str | None = None,
    token: str | None = None,
) -> Response:
    with _db(request).read() as conn:
        context = {
            "nav": "devices",
            "devices": catalogue.list_devices(conn),
            "locations": catalogue.list_locations(conn),
            "error": error,
            "new_device_id": new_device_id,
            "token": token,
        }
    return render(request, "devices.html", context, status=400 if error else 200)


@router.get("/devices")
def devices(request: Request) -> Response:
    return _devices_page(request)


@router.post("/devices")
def create_device(
    request: Request, id: Text = "", name: Text = "", location_id: Text = ""
) -> Response:
    """Answers with the page itself, not a redirect: this is the one time the token is shown."""
    device_id = id.strip()
    try:
        with _db(request).write() as conn:
            token = catalogue.create_device(conn, device_id, name.strip() or device_id, location_id)
    except CatalogueError as exc:
        return _devices_page(request, exc.code)
    response = _devices_page(request, new_device_id=device_id, token=token)
    response.headers["Cache-Control"] = "no-store"
    return response


@router.post("/devices/{device_id}/move")
def move_device(request: Request, device_id: str, location_id: Text = "") -> Response:
    try:
        with _db(request).write() as conn:
            catalogue.move_device(conn, device_id, location_id)
    except CatalogueError as exc:
        return _devices_page(request, exc.code)
    return _redirect("/admin/devices")


@router.post("/devices/{device_id}/revoke")
def revoke_device(request: Request, device_id: str) -> Response:
    try:
        with _db(request).write() as conn:
            catalogue.revoke_device(conn, device_id)
    except CatalogueError as exc:
        return _devices_page(request, exc.code)
    return _redirect("/admin/devices")


# --- settings ----------------------------------------------------------------

_IBAN = re.compile(r"^[A-Z]{2}\d{2}[A-Z0-9]{11,30}$")
_PURPOSE_CODE = re.compile(r"^[A-Z]{4}$")


def _valid_iban(iban: str) -> bool:
    """The ISO 13616 check (mod 97), so a typo does not end up in every QR code."""
    if not _IBAN.match(iban):
        return False
    rearranged = iban[4:] + iban[:4]
    return int("".join(str(int(char, 36)) for char in rearranged)) % 97 == 1


def _settings_page(
    request: Request,
    *,
    error: str | None = None,
    bank: BankSettings | None = None,
    presets: str | None = None,
) -> Response:
    """`bank` and `presets` carry what was typed when a form is shown again."""
    with _db(request).read() as conn:
        stored_bank = catalogue.get_bank(conn)
        stored_presets = " ".join(euros(cents) for cents in catalogue.get_topup_presets(conn))
    context = {
        "nav": "settings",
        "bank_enabled": bank is not None or stored_bank is not None,
        "bank": bank or stored_bank,
        "presets": stored_presets if presets is None else presets,
        "error": error,
        "saved": error is None and "saved" in request.query_params,
    }
    return render(request, "settings.html", context, status=400 if error else 200)


@router.get("/settings")
def settings_page(request: Request) -> Response:
    return _settings_page(request)


@router.post("/settings/bank")
def save_bank(
    request: Request,
    enabled: Text = "",
    recipient_name: Text = "",
    recipient_street: Text = "",
    recipient_city: Text = "",
    iban: Text = "",
    purpose_code: Text = "",
    purpose_text: Text = "",
) -> Response:
    """Unticking "enabled" stores no bank details at all: the snapshot's `bank` is null."""
    bank = None
    if enabled:
        bank = BankSettings(
            recipient_name=recipient_name.strip(),
            recipient_street=recipient_street.strip(),
            recipient_city=recipient_city.strip(),
            iban="".join(iban.split()).upper(),
            purpose_code=purpose_code.strip().upper(),
            purpose_text=purpose_text.strip(),
        )
        if not (
            bank.recipient_name
            and bank.recipient_street
            and bank.recipient_city
            and bank.purpose_text
        ):
            return _settings_page(request, error="bank_incomplete", bank=bank)
        if not _valid_iban(bank.iban):
            return _settings_page(request, error="invalid_iban", bank=bank)
        if not _PURPOSE_CODE.match(bank.purpose_code):
            return _settings_page(request, error="invalid_purpose_code", bank=bank)
    with _db(request).write() as conn:
        catalogue.set_bank(conn, bank)
    return _redirect("/admin/settings?saved")


@router.post("/settings/presets")
def save_presets(request: Request, presets: Text = "") -> Response:
    try:
        cents = [parse_euros(part) for part in presets.split()]
        with _db(request).write() as conn:
            catalogue.set_topup_presets(conn, cents)
    except (FormError, CatalogueError):
        return _settings_page(request, error="invalid_presets", presets=presets)
    return _redirect("/admin/settings?saved")


router.include_router(accounts.router)
