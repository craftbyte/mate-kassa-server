-- Member cards (spec 2.3 and 2.4): a projection, rebuildable from events alone.

-- Finds the events of one card, so that an added and a removed event can
-- arrive in either order.
CREATE INDEX events_card ON events (json_extract(payload, '$.card_id'));

CREATE TABLE cards (
    card_id    TEXT PRIMARY KEY,
    account_id TEXT NOT NULL,
    name       TEXT NOT NULL,
    added_at   TEXT NOT NULL,              -- created_at of the card_added event
    removed    INTEGER NOT NULL DEFAULT 0  -- 1: a card_removed names this card
);
CREATE INDEX cards_account ON cards (account_id);
