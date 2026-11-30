-- The carrier a member credential is read from (spec 4.4): a DESFire card, a
-- FIDO2 key, or a SwissPass card. A card id is honoured only when it is read
-- from the same carrier it was enrolled on. This matters because a SwissPass
-- MediumID is public -- anyone can read it off the card -- so without the type
-- a DESFire (or an emulator) carrying that same id would open the member's
-- account. Rebuildable from events alone, like the rest of the cards projection.

-- Existing rows predate the `card_type` payload field: a FIDO2 key is the one
-- the stored material still tells apart; everything else was a DESFire card.
ALTER TABLE cards ADD COLUMN card_type TEXT NOT NULL DEFAULT 'desfire';
UPDATE cards SET card_type = 'fido' WHERE fido_credential_id IS NOT NULL;
