# Contract fixtures

JSON fixtures for section 2 of the spec, the contract shared by the server and
the tills. Both implementations are tested against these files. The server
project owns them; the till project copies the folder in unchanged.

| File | Content | What a test does with it |
| --- | --- | --- |
| `valid_events.json` | `cases[]` of `{name, event}` | Every `event` passes validation and is stored as received |
| `invalid_events.json` | `cases[]` of `{name, reason, event}` | Every `event` is rejected (server: 422 `invalid_event`) |
| `projection.json` | `events[]` and `expected` | Applying `events` in any order gives `expected` |
| `bank_reference.json` | `check_digits[]` and `references[]` | The check digit and reference functions of 2.6 reproduce them |

Events are envelopes as pushed, so without `server_seq`.

## Validation rules the fixtures pin down

"Structure" in 2.5 rule 5 means the following. Everything else is accepted.

- The envelope has exactly these nine keys, all required: `id`, `device_id`,
  `device_seq`, `location_id`, `created_at`, `type`, `account_id`, `amount`,
  `payload`. Any other envelope key, `server_seq` included, is rejected.
- `id`, a non-null `account_id` and a void's `target_id` match
  `^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$`.
- `created_at` is `YYYY-MM-DDTHH:MM:SS.mmmZ` and a real date and time. Digits
  are the ASCII digits `0` to `9` here and in `pin_hash`; in a regex engine
  where `\d` also matches other scripts, write `[0-9]`.
- Integers are JSON integers (not `1.0`, not `true`) within ±(2^53 − 1).
  `device_seq` is at least 1.
- `type` and `device_id` are non-empty strings. `payload` is an object.
- Objects and arrays in a payload nest at most 32 levels deep, the payload
  itself being level 1. This also holds for unknown types.
- Every string, payload included, is valid Unicode text. A lone surrogate (the
  JSON escape `"\ud800"` on its own) is rejected; there is no fixture for it,
  because many JSON parsers refuse to load such a file.
- For the nine known types, the payload has the keys of 2.3 with the right
  types and the field rules of 2.3 hold: username format
  (`^[a-zčšž0-9._-]{2,24}$`), `pin_hash` is null or matches
  `^\$argon2id\$v=19\$m=[0-9]+,t=[0-9]+,p=[0-9]+\$[A-Za-z0-9+/]+\$[A-Za-z0-9+/]+$`,
  payment and account pairing, the item sum, `qty` ≥ 1, the method enum,
  `amount_cents` > 0, `card_id` matches
  `^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$` (a UUID of
  any version), a card's `name` is 1 to 40 characters. A `card_added` for a
  FIDO2 member key also carries `fido_credential_id` and `fido_public_key`,
  both base64url (`^[A-Za-z0-9_-]+$`); a DESFire card omits them.
- The `amount` column of the 2.3 table is part of the shape: 0 for
  `account_created`, `account_updated`, `pin_set`, `void`, `card_added`,
  `card_removed` and cash sales,
  `-total_cents` for balance sales, `+amount_cents` for top-ups.
- `account_id` is required for every known type except `void` and cash sales.
- An optional key (`name`, `active`, `reference`, `reason`) is either absent or
  has a value of the right type. Null is not "absent".
- Unknown payload keys are fine everywhere, also inside sale items. Unknown
  types are accepted with any payload object.

Never a reason to reject: an unknown or inactive account, an unknown product, a
negative balance, a username that is taken, a void of a missing or non-voidable
target, an `adjustment` that does not come from the server, a negative
`unit_price_cents`, the format of `reference`.

## Projection rules the fixtures pin down

`projection.json` lists its events in one possible arrival order. A test should
also apply them shuffled; the result must not change. `expected` holds:

- `accounts`: one entry per account that has any event. `name` is the username
  from the events; `shown_name` is what the UI shows and finds (`name#2` on a
  clash). Both are null for a missing account, which the UI displays as
  "Unknown account" in its own language. `why` explains each entry.
- `voided`: ids of the voided events. Only a `sale`, `topup` or `adjustment`
  that has arrived can be in this list.
- `cards`: one entry per card that has a `card_added`, with the account and
  name of the `card_added` with the smallest `id`, and `removed` true when any
  `card_removed` names the card. A card with only a `card_removed` is not
  listed. A FIDO2 key also has `fido_credential_id` and `fido_public_key` from
  that `card_added`; a DESFire card omits them. `cards_note` is a comment.
- `stored_pin_hashes`: for every `pin_set` event id, the `pin_hash` that is in
  storage after the PIN scrub, which is also what a later pull returns.

Two points where the spec text leaves room, decided here:

- **Balance and unknown types.** The balance is the sum of `amount` over all
  non-voided events with that `account_id`, as 2.4 says, including events of a
  type the node does not know. "Projections ignore unknown types" (2.1) is
  read as: they have no other effect. This keeps old and new nodes in
  agreement when a later version adds a type that moves money.
- **Several `account_created` for one account.** This should not happen. If it
  does, the one with the greatest `id` gives the name, and any
  `account_updated` that sets the name still wins over it.
