"""The event envelope and the structural validation of spec sections 2.2 and 2.3.

What counts as "structure" (rejected with 422 `invalid_event`):

* the envelope: exactly the nine fields of 2.2 with their types; `id` and a
  non-null `account_id` are lowercase hyphenated UUIDv7; `created_at` is UTC
  ISO 8601 with milliseconds and `Z`, in ASCII digits; strings are valid
  Unicode text (no lone surrogates); integers fit in 53 bits (the range every
  JSON implementation carries exactly);
* any payload: objects and arrays nest at most 32 levels deep;
* for the KNOWN types of 2.3, the shape of the payload and the 2.3 field rules
  that can be checked on the event alone: the username format, the PHC form of
  `pin_hash`, the `payment`/`account_id` pairing, `total_cents` equal to the
  item sum, `qty >= 1`, the `method` enum, `amount_cents > 0`, and the `amount`
  column of the 2.3 table (0, `-total_cents` or `+amount_cents`).

What is never rejected, because it needs other events or the catalogue to
judge: unknown or inactive accounts, unknown products, negative balances, a
taken username, a `void` of anything, an `adjustment` from a till.

Unknown types and unknown payload keys are accepted and stored as received.
"""

import secrets
import threading
import time
import uuid
from datetime import UTC, datetime
from typing import Annotated, Any, Literal, NotRequired, TypedDict

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    ValidationError,
)

SERVER_DEVICE_ID = "server"
VOIDABLE_TYPES = ("sale", "topup", "adjustment")
CARD_TYPES = ("card_added", "card_removed")
CARD_NAME_MAX = 40
MAX_INT = 2**53 - 1
# JSON writers and parsers give up at some depth; one stored event beyond it
# would break every pull.
MAX_PAYLOAD_DEPTH = 32

UUID7_PATTERN = r"^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
# A card id is any UUID, lowercase with hyphens: the till makes a random one per card.
UUID_PATTERN = r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
USERNAME_PATTERN = r"^[a-zčšž0-9._-]{2,24}$"
# `[0-9]`, not `\d`: `\d` also matches digits of other scripts, and reports
# compare `created_at` as plain strings.
TIMESTAMP_PATTERN = r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{3}Z$"
PIN_HASH_PATTERN = (
    r"^\$argon2id\$v=19\$m=[0-9]+,t=[0-9]+,p=[0-9]+\$[A-Za-z0-9+/]+\$[A-Za-z0-9+/]+$"
)


class InvalidEvent(ValueError):
    """The event is structurally invalid. The message never quotes field values."""


def _real_timestamp(value: str) -> str:
    try:
        datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ")
    except ValueError:
        raise ValueError("not a real date and time") from None
    return value


def _storable_text(value: str) -> str:
    """A lone surrogate passes as a Python string, but cannot be stored or relayed."""
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("not valid Unicode text") from None
    return value


Uuid7 = Annotated[str, Field(pattern=UUID7_PATTERN)]
Username = Annotated[str, Field(pattern=USERNAME_PATTERN)]
CardId = Annotated[str, Field(pattern=UUID_PATTERN)]
CardName = Annotated[str, Field(min_length=1, max_length=CARD_NAME_MAX), AfterValidator(_storable_text)]
# A FIDO2 member key's verification material, base64url without padding (spec 4.4).
FIDO_B64_PATTERN = r"^[A-Za-z0-9_-]+$"
FidoCredentialId = Annotated[str, Field(pattern=FIDO_B64_PATTERN, max_length=1400)]
FidoPublicKey = Annotated[str, Field(pattern=FIDO_B64_PATTERN, max_length=2048)]
Timestamp = Annotated[str, Field(pattern=TIMESTAMP_PATTERN), AfterValidator(_real_timestamp)]
Int = Annotated[int, Field(ge=-MAX_INT, le=MAX_INT)]
PositiveInt = Annotated[int, Field(ge=1, le=MAX_INT)]
NonEmptyStr = Annotated[str, Field(min_length=1)]

_STRICT = ConfigDict(strict=True, extra="forbid", frozen=True)
_PAYLOAD = ConfigDict(strict=True, extra="allow")


class Event(BaseModel):
    """The envelope of 2.2, without `server_seq`."""

    model_config = _STRICT

    id: Uuid7
    device_id: NonEmptyStr
    device_seq: PositiveInt
    location_id: Annotated[str, AfterValidator(_storable_text)] | None
    created_at: Timestamp
    type: NonEmptyStr
    account_id: Uuid7 | None
    amount: Int
    payload: dict[str, Any] = Field(repr=False)  # a repr may end up in a log


# Payload shapes of 2.3. A key marked `?` in the spec may be absent, but when it
# is present it must have the right type; null is not the same as absent.


class AccountCreated(TypedDict):
    __pydantic_config__ = _PAYLOAD
    name: Username


class AccountUpdated(TypedDict):
    __pydantic_config__ = _PAYLOAD
    name: NotRequired[Username]
    active: NotRequired[bool]


class PinSet(TypedDict):
    __pydantic_config__ = _PAYLOAD
    pin_hash: Annotated[str, Field(pattern=PIN_HASH_PATTERN)] | None


class SaleItem(TypedDict):
    __pydantic_config__ = _PAYLOAD
    product_id: str | None
    name: str
    qty: PositiveInt
    unit_price_cents: Int


class Sale(TypedDict):
    __pydantic_config__ = _PAYLOAD
    payment: Literal["balance", "cash"]
    total_cents: Int
    items: Annotated[list[SaleItem], Field(min_length=1)]


class Topup(TypedDict):
    __pydantic_config__ = _PAYLOAD
    method: Literal["cash", "bank"]
    amount_cents: PositiveInt
    reference: NotRequired[str]


class Adjustment(TypedDict):
    __pydantic_config__ = _PAYLOAD
    note: str


class Void(TypedDict):
    __pydantic_config__ = _PAYLOAD
    target_id: Uuid7
    reason: NotRequired[str]


class CardAdded(TypedDict):
    __pydantic_config__ = _PAYLOAD
    card_id: CardId
    name: CardName
    # Which carrier the id was read from, so a read on one carrier never opens a
    # card enrolled on another (spec 4.4). Absent on events written before the
    # field existed; a reader then falls back to the fido material to tell a key
    # from a DESFire card. When present it must be one of the known carriers.
    card_type: NotRequired[Literal["desfire", "fido", "swisspass"]]
    # Present only for a FIDO2 member key: how a till verifies it (spec 4.4).
    fido_credential_id: NotRequired[FidoCredentialId]
    fido_public_key: NotRequired[FidoPublicKey]


class CardRemoved(TypedDict):
    __pydantic_config__ = _PAYLOAD
    card_id: CardId


_PAYLOADS: dict[str, TypeAdapter] = {
    "account_created": TypeAdapter(AccountCreated),
    "account_updated": TypeAdapter(AccountUpdated),
    "pin_set": TypeAdapter(PinSet),
    "sale": TypeAdapter(Sale),
    "topup": TypeAdapter(Topup),
    "adjustment": TypeAdapter(Adjustment),
    "void": TypeAdapter(Void),
    "card_added": TypeAdapter(CardAdded),
    "card_removed": TypeAdapter(CardRemoved),
}


def parse_envelope(raw: Any) -> Event:
    """Check the envelope of 2.2 only; the payload is taken as any JSON object."""
    try:
        return Event.model_validate(raw)
    except ValidationError as exc:
        raise InvalidEvent(_reason(exc)) from None


def validate_payload(event: Event) -> None:
    """Check the nesting of any payload, and the shape and 2.3 field rules of a known type."""
    if _nested_deeper_than(event.payload, MAX_PAYLOAD_DEPTH):
        raise InvalidEvent(f"payload: nested deeper than {MAX_PAYLOAD_DEPTH} levels")
    adapter = _PAYLOADS.get(event.type)
    if adapter is None:
        return
    try:
        adapter.validate_python(event.payload)
    except ValidationError as exc:
        raise InvalidEvent(_reason(exc, prefix="payload")) from None
    problem = _field_rule_problem(event)
    if problem:
        raise InvalidEvent(problem)


def validate_event(raw: Any) -> Event:
    """Full structural validation of one pushed event."""
    event = parse_envelope(raw)
    validate_payload(event)
    return event


def _nested_deeper_than(value: dict | list, limit: int) -> bool:
    """Whether objects and arrays nest deeper than `limit` levels, `value` being level 1."""
    level = [value]
    for _ in range(limit):
        level = [
            child
            for container in level
            for child in (container.values() if isinstance(container, dict) else container)
            if isinstance(child, dict | list)
        ]
        if not level:
            return False
    return True


def _field_rule_problem(event: Event) -> str | None:
    """The 2.3 rules that tie the payload to the envelope's account_id and amount."""
    payload = event.payload
    match event.type:
        case "account_created" | "account_updated" | "pin_set" | "card_added" | "card_removed":
            if event.account_id is None:
                return f"account_id: required for {event.type}"
            if event.amount != 0:
                return f"amount: must be 0 for {event.type}"
        case "sale":
            total = sum(item["qty"] * item["unit_price_cents"] for item in payload["items"])
            if payload["total_cents"] != total:
                return "payload.total_cents: must equal the sum of qty * unit_price_cents"
            if payload["payment"] == "balance":
                if event.account_id is None:
                    return "account_id: required for a balance sale"
                if event.amount != -total:
                    return "amount: must be -total_cents for a balance sale"
            else:
                if event.account_id is not None:
                    return "account_id: must be null for a cash sale"
                if event.amount != 0:
                    return "amount: must be 0 for a cash sale"
        case "topup":
            if event.account_id is None:
                return "account_id: required for topup"
            if event.amount != payload["amount_cents"]:
                return "amount: must equal amount_cents"
        case "adjustment":
            if event.account_id is None:
                return "account_id: required for adjustment"
        case "void":
            if event.amount != 0:
                return "amount: must be 0 for void"
    return None


def _reason(exc: ValidationError, prefix: str = "") -> str:
    """First problem as `field.path: message`, without the offending value."""
    error = exc.errors(include_input=False, include_url=False)[0]
    path = ".".join(str(part) for part in ((prefix,) if prefix else ()) + error["loc"])
    return f"{path}: {error['msg']}" if path else error["msg"]


def utc_now() -> str:
    """Now as the contract writes times: UTC, ISO 8601, milliseconds, `Z`."""
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


_uuid7_lock = threading.Lock()
_uuid7_last = 0


def _uuid7_local() -> uuid.UUID:
    """UUIDv7 for Python older than 3.14, rising within this process.

    Rising matters because "greatest id wins" (2.4) must follow the order in
    which one origin created its events, also within a single millisecond.
    """
    global _uuid7_last
    with _uuid7_lock:
        # 122 free bits: 48 of Unix milliseconds, then 74 random ones.
        bits = (time.time_ns() // 1_000_000) << 74 | secrets.randbits(74)
        bits = _uuid7_last = max(bits, _uuid7_last + 1)
    head, tail = bits >> 62, bits & (2**62 - 1)  # 48 + 12 bits, then 62 bits
    return uuid.UUID(int=(head >> 12) << 80 | 0x7 << 76 | (head & 0xFFF) << 64 | 0b10 << 62 | tail)


def uuid7() -> str:
    """A new UUIDv7, lowercase with hyphens."""
    generate = getattr(uuid, "uuid7", _uuid7_local)
    return str(generate())
