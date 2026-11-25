"""The sync API of spec section 2.5, under /v1, plus its error format and log line."""

import json
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Annotated, Any

from fastapi import APIRouter, Depends, FastAPI, Query, Request, Response
from fastapi.exception_handlers import (
    http_exception_handler,
    request_validation_exception_handler,
)
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from till_server import catalogue, ledger
from till_server.catalogue import Device
from till_server.db import Database
from till_server.events import utc_now

MAX_PUSH_EVENTS = 500
MAX_PULL_EVENTS = 1000
MAX_SERVER_SEQ = 2**63 - 1  # the greatest SQLite integer
_REJECTION_STATUS = {"wrong_device": 403, "seq_reused": 409, "seq_gap": 409, "invalid_event": 422}

log = logging.getLogger("till_server.sync")


class ApiError(Exception):
    """An error answered as `{"error": code, "detail": text}`."""

    def __init__(self, status: int, code: str, detail: str, **extra: Any) -> None:
        super().__init__(f"{code}: {detail}")
        self.status = status
        self.body = {"error": code, "detail": detail, **extra}


def get_db(request: Request) -> Database:
    return request.app.state.db


def current_device(request: Request, db: Annotated[Database, Depends(get_db)]) -> Device:
    """Authenticate the bearer token; a bad or revoked one gives 401."""
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() == "bearer" and token.strip():
        with db.write() as conn:
            device = catalogue.authenticate_device(conn, token.strip())
        if device is not None:
            request.state.device_id = device.device_id
            return device
    raise ApiError(401, "unauthorized", "missing, unknown or revoked device token")


CurrentDevice = Annotated[Device, Depends(current_device)]
Db = Annotated[Database, Depends(get_db)]

router = APIRouter(prefix="/v1")


async def push_body(request: Request, device: CurrentDevice) -> list[Any]:
    """The events of a POST /v1/events body, read only once the token is accepted.

    FastAPI parses a declared body before it resolves dependencies, so a
    revoked device with an unreadable body would get 422 instead of 401.
    Each event is checked by the ledger, in order.
    """
    try:
        body = json.loads(await request.body())
    except (ValueError, RecursionError):
        raise ApiError(422, "invalid_request", "body: not valid JSON") from None
    events = body.get("events") if isinstance(body, dict) else None
    if not isinstance(events, list):
        raise ApiError(422, "invalid_request", 'body: expected {"events": [...]}')
    return events


@router.get("/device/me")
def device_me(device: CurrentDevice, db: Db) -> dict[str, Any]:
    with db.read() as conn:
        head = ledger.head_server_seq(conn)
    return {
        "device_id": device.device_id,
        "device_no": device.device_no,
        "location_id": device.location_id,
        "location_name": device.location_name,
        "last_device_seq": device.last_device_seq,
        "head_server_seq": head,
        "server_time": utc_now(),
    }


@router.post("/events")
def push_events(
    events: Annotated[list[Any], Depends(push_body)], request: Request, device: CurrentDevice, db: Db
) -> dict[str, int]:
    if len(events) > MAX_PUSH_EVENTS:
        raise ApiError(413, "batch_too_large", f"at most {MAX_PUSH_EVENTS} events per request")
    try:
        with db.write() as conn:
            result = ledger.append_events(conn, device.device_id, events)
            head = ledger.head_server_seq(conn)
    except ledger.RejectedBatch as exc:
        extra = {} if exc.expected is None else {"expected": exc.expected}
        raise ApiError(_REJECTION_STATUS[exc.code], exc.code, exc.detail, **extra) from None
    request.state.events_accepted = len(result.accepted)
    return {"last_device_seq": result.last_device_seq, "head_server_seq": head}


@router.get("/events")
def pull_events(
    request: Request,
    device: CurrentDevice,
    db: Db,
    after: Annotated[int, Query(ge=0, le=MAX_SERVER_SEQ)] = 0,
    limit: Annotated[int, Query(ge=1, le=MAX_PULL_EVENTS)] = MAX_PULL_EVENTS,
) -> dict[str, Any]:
    with db.read() as conn:
        events = ledger.events_after(conn, after, limit + 1)
        head = ledger.head_server_seq(conn)
    has_more = len(events) > limit
    events = events[:limit]
    request.state.events_returned = len(events)
    return {"events": events, "head_server_seq": head, "has_more": has_more}


@router.get("/snapshot")
def snapshot(request: Request, device: CurrentDevice, db: Db) -> Response:
    with db.read() as conn:
        body = catalogue.snapshot(conn)
    etag = f'"{body["version"]}"'
    sent = request.headers.get("If-None-Match", "").split(",")
    known = [tag.strip().removeprefix("W/") for tag in sent]
    if etag in known:
        return Response(status_code=304, headers={"ETag": etag})
    return JSONResponse(body, headers={"ETag": etag})


def install(app: FastAPI) -> None:
    """Mount the sync API with its error format and its one log line per request."""
    app.include_router(router)
    app.add_exception_handler(ApiError, _api_error)
    app.add_exception_handler(RequestValidationError, _validation_error)
    app.add_exception_handler(StarletteHTTPException, _http_error)
    app.middleware("http")(_log_sync_request)


def _is_sync(request: Request) -> bool:
    return request.url.path.startswith("/v1/")


async def _api_error(request: Request, exc: ApiError) -> JSONResponse:
    return JSONResponse(exc.body, status_code=exc.status)


async def _validation_error(request: Request, exc: RequestValidationError) -> Response:
    if not _is_sync(request):
        return await request_validation_exception_handler(request, exc)
    # Only the place and the message of each problem: never the input itself.
    detail = "; ".join(
        f"{'.'.join(str(part) for part in error['loc'])}: {error['msg']}" for error in exc.errors()
    )
    return JSONResponse({"error": "invalid_request", "detail": detail}, status_code=422)


async def _http_error(request: Request, exc: StarletteHTTPException) -> Response:
    if not _is_sync(request):
        return await http_exception_handler(request, exc)
    codes = {404: "not_found", 405: "method_not_allowed"}
    return JSONResponse(
        {"error": codes.get(exc.status_code, "http_error"), "detail": str(exc.detail)},
        status_code=exc.status_code,
        headers=exc.headers,
    )


async def _log_sync_request(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    """One line per sync request: device, events accepted and returned, duration.

    Only counts are logged. Payloads and PIN hashes never reach the log.
    """
    if not _is_sync(request):
        return await call_next(request)
    state = request.state  # shared with the handler, which fills in the counts
    started = time.perf_counter()
    status = 500
    try:
        response = await call_next(request)
        status = response.status_code
        return response
    finally:
        log.info(
            "device=%s %s %s status=%d accepted=%d returned=%d duration_ms=%.1f",
            getattr(state, "device_id", "-"),
            request.method,
            request.url.path,
            status,
            getattr(state, "events_accepted", 0),
            getattr(state, "events_returned", 0),
            (time.perf_counter() - started) * 1000,
        )
