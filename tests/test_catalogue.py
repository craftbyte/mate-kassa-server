"""Products, locations, devices and settings."""

import pytest

from till_server import catalogue
from till_server.catalogue import BankSettings, CatalogueError, Product

BANK = BankSettings(
    recipient_name="Hackspace",
    recipient_street="Example Street 1",
    recipient_city="1000 Ljubljana",
    iban="SI56192001234567892",
    purpose_code="OTHR",
    purpose_text="Top-up {name}",
)


@pytest.fixture
def conn(db):
    with db.write() as connection:
        catalogue.create_location(connection, "kitchen", "Kitchen")
        catalogue.create_location(connection, "workshop", "Workshop")
        yield connection


def refused(code: str):
    """Expect a CatalogueError with this code."""

    class Check:
        def __enter__(self):
            self.raises = pytest.raises(CatalogueError)
            self.info = self.raises.__enter__()

        def __exit__(self, *exc):
            result = self.raises.__exit__(*exc)
            assert self.info.value.code == code
            return result

    return Check()


def test_every_catalogue_change_bumps_the_snapshot_version_by_one(conn):
    changes = [
        lambda: catalogue.create_location(conn, "bar", "Bar"),
        lambda: catalogue.rename_location(conn, "bar", "The Bar"),
        lambda: catalogue.create_product(conn, Product(id="cola", name="Cola", price_cents=250)),
        lambda: catalogue.update_product(conn, Product(id="cola", name="Cola", price_cents=270)),
        lambda: catalogue.update_product(
            conn, Product(id="cola", name="Cola", price_cents=270, active=False)
        ),
        lambda: catalogue.set_bank(conn, BANK),
        lambda: catalogue.set_bank(conn, None),
        lambda: catalogue.set_topup_presets(conn, [1000, 2000]),
    ]
    for change in changes:
        before = catalogue.snapshot_version(conn)
        change()
        assert catalogue.snapshot_version(conn) == before + 1


def test_refused_changes_and_device_changes_leave_the_version_alone(conn):
    before = catalogue.snapshot_version(conn)
    with refused("unknown_location"):
        catalogue.rename_location(conn, "nowhere", "Nowhere")
    catalogue.create_device(conn, "till-a", "Till A", "kitchen")
    catalogue.move_device(conn, "till-a", "workshop")
    catalogue.revoke_device(conn, "till-a")
    assert catalogue.snapshot_version(conn) == before


def test_product_round_trip_with_barcodes_and_locations(conn):
    product = Product(
        id="cola-05",
        name="Cola 0.5 l",
        price_cents=250,
        category="Drinks",
        sort=10,
        barcodes=["5901234123457", "4006381333931"],
        location_ids=["workshop", "kitchen"],
    )
    catalogue.create_product(conn, product)
    stored = catalogue.get_product(conn, "cola-05")
    assert stored.barcodes == ["4006381333931", "5901234123457"]
    assert stored.location_ids == ["kitchen", "workshop"]
    assert (stored.name, stored.price_cents, stored.category, stored.sort, stored.active) == (
        "Cola 0.5 l", 250, "Drinks", 10, True,
    )

    catalogue.update_product(conn, Product(id="cola-05", name="Cola", price_cents=300, active=False))
    stored = catalogue.get_product(conn, "cola-05")
    assert (stored.name, stored.price_cents, stored.active) == ("Cola", 300, False)
    assert stored.barcodes == [] and stored.location_ids == []
    assert catalogue.get_product(conn, "fanta") is None


def test_products_are_listed_by_sort_then_name(conn):
    catalogue.create_product(conn, Product(id="b", name="Beta", price_cents=1, sort=20))
    catalogue.create_product(conn, Product(id="c", name="Gamma", price_cents=1, sort=10))
    catalogue.create_product(conn, Product(id="a", name="Alpha", price_cents=1, sort=20))
    assert [p.id for p in catalogue.list_products(conn)] == ["c", "a", "b"]


def test_a_barcode_belongs_to_one_product(conn):
    catalogue.create_product(conn, Product(id="cola", name="Cola", price_cents=250, barcodes=["111"]))
    with refused("barcode_taken"):
        catalogue.create_product(conn, Product(id="fanta", name="Fanta", price_cents=250, barcodes=["111"]))
    catalogue.create_product(conn, Product(id="fanta", name="Fanta", price_cents=250))
    with refused("barcode_taken"):
        catalogue.update_product(conn, Product(id="fanta", name="Fanta", price_cents=250, barcodes=["111"]))
    # Keeping one's own barcode on an update is fine.
    catalogue.update_product(conn, Product(id="cola", name="Cola", price_cents=260, barcodes=["111", "222"]))
    assert catalogue.get_product(conn, "cola").barcodes == ["111", "222"]


def test_product_rules(conn):
    catalogue.create_product(conn, Product(id="cola", name="Cola", price_cents=250))
    with refused("duplicate_id"):
        catalogue.create_product(conn, Product(id="cola", name="Cola again", price_cents=250))
    with refused("unknown_product"):
        catalogue.update_product(conn, Product(id="fanta", name="Fanta", price_cents=250))
    with refused("invalid_id"):
        catalogue.create_product(conn, Product(id="Not A Slug", name="X", price_cents=250))
    with refused("invalid_value"):
        catalogue.create_product(conn, Product(id="free", name="  ", price_cents=250))
    with refused("invalid_value"):
        catalogue.create_product(conn, Product(id="neg", name="Negative", price_cents=-1))
    with refused("unknown_location"):
        catalogue.create_product(conn, Product(id="x", name="X", price_cents=1, location_ids=["moon"]))
    assert [p.id for p in catalogue.list_products(conn)] == ["cola"]


def test_location_rules(conn):
    with refused("duplicate_id"):
        catalogue.create_location(conn, "kitchen", "Another kitchen")
    with refused("invalid_id"):
        catalogue.create_location(conn, "Kitchen 2", "Kitchen 2")
    with refused("invalid_value"):
        catalogue.rename_location(conn, "kitchen", "")
    catalogue.rename_location(conn, "kitchen", "Big kitchen")
    assert [(l.id, l.name) for l in catalogue.list_locations(conn)] == [
        ("kitchen", "Big kitchen"),
        ("workshop", "Workshop"),
    ]


def test_device_lifecycle(conn):
    token = catalogue.create_device(conn, "till-kitchen", "Kitchen till", "kitchen")
    other = catalogue.create_device(conn, "till-workshop", "Workshop till", "workshop")
    assert len(bytes.fromhex(token)) == 32 and token != other

    stored = conn.execute("SELECT token_sha256 FROM devices WHERE device_id = 'till-kitchen'").fetchone()[0]
    assert stored == catalogue.hash_token(token) and token not in stored  # only the hash is kept

    device = catalogue.authenticate_device(conn, token)
    assert (device.device_id, device.device_no, device.location_name) == ("till-kitchen", 1, "Kitchen")
    assert catalogue.authenticate_device(conn, "nonsense") is None

    catalogue.move_device(conn, "till-kitchen", "workshop")
    assert catalogue.authenticate_device(conn, token).location_id == "workshop"

    catalogue.revoke_device(conn, "till-kitchen")
    assert catalogue.authenticate_device(conn, token) is None
    devices = catalogue.list_devices(conn)
    assert [d.device_no for d in devices] == [1, 2]  # the server origin is not a till
    assert devices[0].revoked_at is not None and devices[0].last_seen_at is not None
    assert devices[1].revoked_at is None


def test_device_rules(conn):
    catalogue.create_device(conn, "till-a", "Till A", "kitchen")
    with refused("duplicate_id"):
        catalogue.create_device(conn, "till-a", "Till A again", "kitchen")
    with refused("invalid_id"):
        catalogue.create_device(conn, "server", "Impostor", "kitchen")
    with refused("unknown_location"):
        catalogue.create_device(conn, "till-b", "Till B", "moon")
    with refused("unknown_device"):
        catalogue.move_device(conn, "till-z", "kitchen")
    with refused("unknown_device"):
        catalogue.revoke_device(conn, "server")
    with refused("unknown_location"):
        catalogue.move_device(conn, "till-a", "moon")


def test_settings_round_trip_and_snapshot(conn):
    assert catalogue.get_bank(conn) is None
    assert catalogue.get_topup_presets(conn) == [500, 1000, 2000, 5000]

    catalogue.set_bank(conn, BANK)
    catalogue.set_topup_presets(conn, [1000, 2500])
    with refused("invalid_value"):
        catalogue.set_topup_presets(conn, [1000, 0])

    assert catalogue.get_bank(conn) == BANK
    snapshot = catalogue.snapshot(conn)
    assert snapshot["bank"]["iban"] == "SI56192001234567892"
    assert snapshot["bank"]["purpose_text"] == "Top-up {name}"
    assert snapshot["topup_presets_cents"] == [1000, 2500]
    assert snapshot["version"] == catalogue.snapshot_version(conn)
