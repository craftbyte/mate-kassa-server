-- Spec section 3. Columns beyond the spec's sketch are constraints only.

CREATE TABLE events (
    server_seq  INTEGER PRIMARY KEY AUTOINCREMENT,
    id          TEXT NOT NULL UNIQUE,
    device_id   TEXT NOT NULL,
    device_seq  INTEGER NOT NULL,
    location_id TEXT,
    created_at  TEXT NOT NULL,
    received_at TEXT NOT NULL,
    type        TEXT NOT NULL,
    account_id  TEXT,
    amount      INTEGER NOT NULL DEFAULT 0,
    payload     TEXT NOT NULL,  -- JSON as received (see the PIN scrub in 2.4)
    UNIQUE (device_id, device_seq)
);
CREATE INDEX events_account ON events (account_id);
-- Finds the voids of a target, so a void can arrive before or after it.
CREATE INDEX events_void_target ON events (json_extract(payload, '$.target_id'))
    WHERE type = 'void';

CREATE TABLE locations (
    id   TEXT PRIMARY KEY,
    name TEXT NOT NULL
);

CREATE TABLE devices (
    device_id       TEXT PRIMARY KEY,
    device_no       INTEGER NOT NULL UNIQUE,
    name            TEXT NOT NULL,
    location_id     TEXT REFERENCES locations (id),
    token_sha256    TEXT UNIQUE,
    last_device_seq INTEGER NOT NULL DEFAULT 0,
    last_seen_at    TEXT,
    revoked_at      TEXT
);
-- Origin of events created in the admin UI. It has no token, so it cannot log in.
INSERT INTO devices (device_id, device_no, name) VALUES ('server', 0, 'Server');

CREATE TABLE products (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    price_cents INTEGER NOT NULL,
    category    TEXT NOT NULL DEFAULT '',
    sort        INTEGER NOT NULL DEFAULT 0,
    active      INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE product_barcodes (
    barcode    TEXT PRIMARY KEY,
    product_id TEXT NOT NULL REFERENCES products (id)
);

CREATE TABLE product_locations (
    product_id  TEXT NOT NULL REFERENCES products (id),
    location_id TEXT NOT NULL REFERENCES locations (id),
    PRIMARY KEY (product_id, location_id)
);

-- Values are JSON.
CREATE TABLE settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
INSERT INTO settings (key, value) VALUES
    ('snapshot_version', '1'),
    ('topup_presets_cents', '[500, 1000, 2000, 5000]'),
    ('bank', 'null');

-- Projections, rebuildable from events alone.
CREATE TABLE accounts (
    account_id    TEXT PRIMARY KEY,
    name          TEXT,                         -- NULL: no account_created yet
    active        INTEGER NOT NULL DEFAULT 1,
    balance_cents INTEGER NOT NULL DEFAULT 0,
    pin_hash      TEXT
);
CREATE INDEX accounts_name ON accounts (name);

CREATE TABLE voided (
    target_id TEXT PRIMARY KEY
);

-- Username clash (2.4): the smallest account_id keeps the name, the others are
-- shown as name#2, name#3, ... Computed on read, so it can never go stale.
CREATE VIEW accounts_shown AS
SELECT
    account_id,
    name,
    CASE
        WHEN name IS NULL THEN NULL
        WHEN row_number() OVER same_name = 1 THEN name
        ELSE name || '#' || row_number() OVER same_name
    END AS shown_name,
    active,
    balance_cents,
    pin_hash IS NOT NULL AS has_pin
FROM accounts
WINDOW same_name AS (PARTITION BY name ORDER BY account_id);
