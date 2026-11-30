-- The carrier a member credential is read from (spec 4.4): a DESFire card, a
-- FIDO2 key, or a SwissPass card. A card id is honoured only when it is read
-- from the same carrier it was enrolled on. This matters because a SwissPass
-- MediumID is public -- anyone can read it off the card -- so without the type
-- a DESFire (or an emulator) carrying that same id would open the member's
-- account. Rebuildable from events alone, like the rest of the cards projection.

-- Existing rows predate the `card_type` payload field, so infer it as the
-- projection does: a FIDO2 key is the one the stored material tells apart; of the
-- rest, a till-made DESFire id is a genuine version-4 UUID (version nibble '4' at
-- position 15 and an RFC-4122 variant nibble 8/9/a/b at position 20), while a
-- SwissPass carries its own MediumID, which is not. (A MediumID may happen to have
-- a '4' there -- it is the variant that tells them apart.)
ALTER TABLE cards ADD COLUMN card_type TEXT NOT NULL DEFAULT 'desfire';
UPDATE cards SET card_type = CASE
    WHEN fido_credential_id IS NOT NULL THEN 'fido'
    WHEN substr(card_id, 15, 1) = '4' AND lower(substr(card_id, 20, 1)) IN ('8', '9', 'a', 'b')
        THEN 'desfire'
    ELSE 'swisspass'
END;
