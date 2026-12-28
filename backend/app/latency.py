"""Server-only trip timings. Dotted stage paths are inclusive of their children."""

from contextlib import contextmanager
from contextvars import ContextVar
import json
import logging
import time
from uuid import uuid4

from starlette.types import ASGIApp, Receive, Scope, Send

logger = logging.getLogger(__name__)
_request = ContextVar("trip_latency", default=None)


def count(key: str, amount: int = 1) -> None:
    metrics = _request.get()
    if metrics is not None:
        metrics[key] += amount


@contextmanager
def timed(stage: str, *, pending_error=None, **fields):
    """Only pass locally defined categories and numeric metadata to this logger."""
    started = time.perf_counter()
    try:
        yield fields
    except BaseException as exc:
        if exc is not pending_error:
            fields["error_type"] = type(exc).__name__
        raise
    finally:
        elapsed = time.perf_counter() - started
        metrics = _request.get()
        event = dict(event="trip_latency", stage=stage, inclusive_seconds=round(elapsed, 6),
                     request_id=metrics["request_id"] if metrics else None, **fields)
        if stage == "trip" and metrics:
            event.update(metrics)
        logger.info("%s", json.dumps(event, separators=(",", ":")))


class TripLatencyMiddleware:
    """Time the ASGI call including validation, serialization and response send."""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if (scope["type"] != "http" or scope["method"] != "POST"
                or scope["path"] not in {"/api/trip/plan", "/api/trip/explanation"}):
            return await self.app(scope, receive, send)

        token = _request.set(dict(request_id=uuid4().hex, eligible_stops=0, cache_hits=0,
                                  cache_misses=0, cache_bypasses=0, http_attempts=0))
        try:
            with timed("trip", operation=scope["path"].rsplit("/", 1)[-1]) as fields:
                async def record_status(message):
                    if message["type"] == "http.response.start":
                        fields["status"] = message["status"]
                    await send(message)

                await self.app(scope, receive, record_status)
        finally:
            _request.reset(token)
