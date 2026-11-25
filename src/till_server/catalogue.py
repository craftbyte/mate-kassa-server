"""Products, locations, devices and settings: what the admin UI edits.

Every function takes a connection from `Database.write()` or `Database.read()`.
Each change to products, locations or settings raises `snapshot_version` by 1
in the caller's transaction, so tills notice it on their next snapshot poll.
Devices are not part of the snapshot and do not touch the version.
"""

import hashlib
import json
import re
import secrets
import sqlite3
from dataclasses import asdict, dataclass, field
from typing import Any

from till_server.events import SERVER_DEVICE_ID, utc_now

_SLUG = re.compile(r"^[a-z0-9][a-z0-9._-]{0,39}$")


class CatalogueError(ValueError):
    """A change was refused. `code` is stable, so templates can translate it."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class Location:
    id: str
    name: str


@dataclass(frozen=True)
class Product:
    id: str
    name: str
    price_cents: int
    category: str = ""
    sort: int = 0
    active: bool = True
    barcodes: list[str] = field(default_factory=list)
    location_ids: list[str] = field(default_factory=list)  # empty: sold everywhere


@dataclass(frozen=True)
class Device:
    device_id: str
    device_no: int
    name: str
    location_id: str | None
    location_name: str | None
    last_device_seq: int
    last_seen_at: str | None
    revoked_at: str | None


@dataclass(frozen=True)
class BankSettings:
    recipient_name: str
    recipient_street: str
    recipient_city: str
    iban: str
    purpose_code: str
    purpose_text: str  # may contain {name}, which the till fills in


# --- locations ---------------------------------------------------------------


def list_locations(conn: sqlite3.Connection) -> list[Location]:
    rows = conn.execute("SELECT id, name FROM locations ORDER BY name, id")
    return [Location(row["id"], row["name"]) for row in rows]


def create_location(conn: sqlite3.Connection, location_id: str, name: str) -> None:
    _check_slug(location_id)
    name = _required(name, "name")
    if conn.execute("SELECT 1 FROM locations WHERE id = ?", (location_id,)).fetchone():
        raise CatalogueError("duplicate_id", f"location {location_id} already exists")
    conn.execute("INSERT INTO locations (id, name) VALUES (?, ?)", (location_id, name))
    _bump_snapshot_version(conn)


def rename_location(conn: sqlite3.Connection, location_id: str, name: str) -> None:
    name = _required(name, "name")
    _check_location(conn, location_id)
    conn.execute("UPDATE locations SET name = ? WHERE id = ?", (name, location_id))
    _bump_snapshot_version(conn)


# --- products ----------------------------------------------------------------


def list_products(conn: sqlite3.Connection) -> list[Product]:
    """Every product, inactive ones included, in display order."""
    barcodes: dict[str, list[str]] = {}
    for row in conn.execute("SELECT product_id, barcode FROM product_barcodes ORDER BY barcode"):
        barcodes.setdefault(row["product_id"], []).append(row["barcode"])
    locations: dict[str, list[str]] = {}
    for row in conn.execute(
        "SELECT product_id, location_id FROM product_locations ORDER BY location_id"
    ):
        locations.setdefault(row["product_id"], []).append(row["location_id"])
    rows = conn.execute(
        "SELECT id, name, price_cents, category, sort, active FROM products ORDER BY sort, name, id"
    )
    return [
        Product(
            id=row["id"],
            name=row["name"],
            price_cents=row["price_cents"],
            category=row["category"],
            sort=row["sort"],
            active=bool(row["active"]),
            barcodes=barcodes.get(row["id"], []),
            location_ids=locations.get(row["id"], []),
        )
        for row in rows
    ]


def get_product(conn: sqlite3.Connection, product_id: str) -> Product | None:
    return next((p for p in list_products(conn) if p.id == product_id), None)


def create_product(conn: sqlite3.Connection, product: Product) -> None:
    _check_slug(product.id)
    if conn.execute("SELECT 1 FROM products WHERE id = ?", (product.id,)).fetchone():
        raise CatalogueError("duplicate_id", f"product {product.id} already exists")
    _write_product(conn, product)


def update_product(conn: sqlite3.Connection, product: Product) -> None:
    """Replace everything about a product except its id. There is no delete."""
    if not conn.execute("SELECT 1 FROM products WHERE id = ?", (product.id,)).fetchone():
        raise CatalogueError("unknown_product", f"product {product.id} does not exist")
    _write_product(conn, product)


def _write_product(conn: sqlite3.Connection, product: Product) -> None:
    name = _required(product.name, "name")
    if product.price_cents < 0:
        raise CatalogueError("invalid_value", "price_cents must not be negative")
    barcodes = sorted({_required(code, "barcode") for code in product.barcodes})
    for barcode in barcodes:
        owner = conn.execute(
            "SELECT product_id FROM product_barcodes WHERE barcode = ?", (barcode,)
        ).fetchone()
        if owner and owner["product_id"] != product.id:
            raise CatalogueError(
                "barcode_taken", f"barcode {barcode} belongs to {owner['product_id']}"
            )
    location_ids = sorted(set(product.location_ids))
    for location_id in location_ids:
        _check_location(conn, location_id)

    conn.execute(
        "INSERT INTO products (id, name, price_cents, category, sort, active) "
        "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (id) DO UPDATE SET name = excluded.name, "
        "price_cents = excluded.price_cents, category = excluded.category, "
        "sort = excluded.sort, active = excluded.active",
        (
            product.id,
            name,
            product.price_cents,
            product.category.strip(),
            product.sort,
            int(product.active),
        ),
    )
    conn.execute("DELETE FROM product_barcodes WHERE product_id = ?", (product.id,))
    conn.executemany(
        "INSERT INTO product_barcodes (barcode, product_id) VALUES (?, ?)",
        [(barcode, product.id) for barcode in barcodes],
    )
    conn.execute("DELETE FROM product_locations WHERE product_id = ?", (product.id,))
    conn.executemany(
        "INSERT INTO product_locations (product_id, location_id) VALUES (?, ?)",
        [(product.id, location_id) for location_id in location_ids],
    )
    _bump_snapshot_version(conn)


# --- devices -----------------------------------------------------------------

_DEVICE_QUERY = (
    "SELECT d.device_id, d.device_no, d.name, d.location_id, l.name AS location_name, "
    "d.last_device_seq, d.last_seen_at, d.revoked_at "
    "FROM devices AS d LEFT JOIN locations AS l ON l.id = d.location_id "
)


def _device(row: sqlite3.Row) -> Device:
    return Device(**dict(row))


def list_devices(conn: sqlite3.Connection) -> list[Device]:
    """The tills in device_no order, revoked ones included; not the `server` origin."""
    rows = conn.execute(_DEVICE_QUERY + "WHERE d.device_no > 0 ORDER BY d.device_no")
    return [_device(row) for row in rows]


def create_device(conn: sqlite3.Connection, device_id: str, name: str, location_id: str) -> str:
    """Register a till and return its token. The token cannot be read again."""
    _check_slug(device_id)
    name = _required(name, "name")
    _check_location(conn, location_id)
    if conn.execute("SELECT 1 FROM devices WHERE device_id = ?", (device_id,)).fetchone():
        raise CatalogueError("duplicate_id", f"device {device_id} already exists")
    # Devices are never deleted, so numbers count up from 1 and are never reused.
    (device_no,) = conn.execute("SELECT max(device_no) + 1 FROM devices").fetchone()
    token = secrets.token_hex(32)  # 32 random bytes
    conn.execute(
        "INSERT INTO devices (device_id, device_no, name, location_id, token_sha256) "
        "VALUES (?, ?, ?, ?, ?)",
        (device_id, device_no, name, location_id, hash_token(token)),
    )
    return token


def move_device(conn: sqlite3.Connection, device_id: str, location_id: str) -> None:
    _check_till(conn, device_id)
    _check_location(conn, location_id)
    conn.execute("UPDATE devices SET location_id = ? WHERE device_id = ?", (location_id, device_id))


def revoke_device(conn: sqlite3.Connection, device_id: str) -> None:
    """Stop accepting the device's token. Its events stay."""
    _check_till(conn, device_id)
    conn.execute(
        "UPDATE devices SET revoked_at = ? WHERE device_id = ? AND revoked_at IS NULL",
        (utc_now(), device_id),
    )


def authenticate_device(conn: sqlite3.Connection, token: str) -> Device | None:
    """The device a bearer token belongs to, or None when unknown or revoked.

    Needs a write connection: it also records `last_seen_at`.
    """
    row = conn.execute(
        _DEVICE_QUERY + "WHERE d.token_sha256 = ? AND d.revoked_at IS NULL", (hash_token(token),)
    ).fetchone()
    if row is None:
        return None
    conn.execute(
        "UPDATE devices SET last_seen_at = ? WHERE device_id = ?", (utc_now(), row["device_id"])
    )
    return _device(row)


def hash_token(token: str) -> str:
    """Tokens are stored as the SHA-256 of the string the till presents."""
    return hashlib.sha256(token.encode()).hexdigest()


# --- settings ----------------------------------------------------------------


def get_bank(conn: sqlite3.Connection) -> BankSettings | None:
    """Bank details for top-up QR codes, or None when bank top-ups are off."""
    value = _get_setting(conn, "bank")
    return BankSettings(**value) if value else None


def set_bank(conn: sqlite3.Connection, bank: BankSettings | None) -> None:
    _set_setting(conn, "bank", asdict(bank) if bank else None)
    _bump_snapshot_version(conn)


def get_topup_presets(conn: sqlite3.Connection) -> list[int]:
    return _get_setting(conn, "topup_presets_cents")


def set_topup_presets(conn: sqlite3.Connection, presets_cents: list[int]) -> None:
    if any(cents <= 0 for cents in presets_cents):
        raise CatalogueError("invalid_value", "top-up presets must be greater than 0")
    _set_setting(conn, "topup_presets_cents", list(presets_cents))
    _bump_snapshot_version(conn)


def snapshot_version(conn: sqlite3.Connection) -> int:
    return _get_setting(conn, "snapshot_version")


def snapshot(conn: sqlite3.Connection) -> dict[str, Any]:
    """The body of GET /v1/snapshot (2.5)."""
    bank = get_bank(conn)
    return {
        "version": snapshot_version(conn),
        "locations": [asdict(location) for location in list_locations(conn)],
        "products": [
            {
                "id": product.id,
                "name": product.name,
                "price_cents": product.price_cents,
                "barcodes": product.barcodes,
                "category": product.category,
                "location_ids": product.location_ids,
                "active": product.active,
                "sort": product.sort,
            }
            for product in list_products(conn)
        ],
        "topup_presets_cents": get_topup_presets(conn),
        "bank": asdict(bank) if bank else None,
    }


# --- helpers -----------------------------------------------------------------


def _get_setting(conn: sqlite3.Connection, key: str) -> Any:
    (value,) = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return json.loads(value)


def _set_setting(conn: sqlite3.Connection, key: str, value: Any) -> None:
    conn.execute(
        "UPDATE settings SET value = ? WHERE key = ?", (json.dumps(value, ensure_ascii=False), key)
    )


def _bump_snapshot_version(conn: sqlite3.Connection) -> None:
    _set_setting(conn, "snapshot_version", snapshot_version(conn) + 1)


def _check_slug(value: str) -> None:
    if not _SLUG.match(value) or value == SERVER_DEVICE_ID:
        raise CatalogueError(
            "invalid_id", "an id is 1 to 40 of a-z, 0-9, '.', '_' and '-', and not 'server'"
        )


def _required(value: str, what: str) -> str:
    value = value.strip()
    if not value:
        raise CatalogueError("invalid_value", f"{what} must not be empty")
    return value


def _check_location(conn: sqlite3.Connection, location_id: str) -> None:
    if not conn.execute("SELECT 1 FROM locations WHERE id = ?", (location_id,)).fetchone():
        raise CatalogueError("unknown_location", f"location {location_id} does not exist")


def _check_till(conn: sqlite3.Connection, device_id: str) -> None:
    row = conn.execute(
        "SELECT 1 FROM devices WHERE device_id = ? AND device_no > 0", (device_id,)
    ).fetchone()
    if row is None:
        raise CatalogueError("unknown_device", f"device {device_id} does not exist")
