"""Async Wikidata adapter. The caller owns the injected httpx client.

Before deployment, set TRAVELFREE_WIKIDATA_USER_AGENT to a descriptive
application identifier containing a real contact URL or email. The default
12-second budget covers network attempts and retry waits, excluding synchronous
JSON decoding and parser execution.
"""

import asyncio
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import math
import random
import time
from typing import Literal

import httpx
from pydantic import TypeAdapter, ValidationError

from app.config import validate_wikidata_user_agent, wikidata_user_agent
from app.enrichment import PlaceEnrichment, WikidataId
from app.places import OSMPlace
from app.latency import count, timed
from app.wikidata_provider import MalformedWikidataIdentity, parse_wikidata_response

ENDPOINT = "https://www.wikidata.org/w/api.php"
_QID = TypeAdapter(WikidataId)
FailureKind = Literal[
    "invalid_qid", "http", "timeout", "connection", "rate_limited",
    "service_unavailable", "api", "malformed_response", "budget_exhausted", "attempts_exhausted",
]


class WikidataProviderError(Exception):
    """A provider failure with a bounded, non-sensitive classification."""

    def __init__(self, kind: FailureKind, *, status_code: int | None = None,
                 last_kind: FailureKind | None = None):
        self.kind = kind
        self.status_code = status_code
        self.last_kind = last_kind
        super().__init__(f"Wikidata provider failure: {kind}")


def _retry_after(value: str | None, now: datetime) -> float | None:
    if not value:
        return None
    value = value.strip()
    if value.isascii() and value.isdigit():
        return float(value) if len(value) <= 10 else math.inf
    try:
        when = parsedate_to_datetime(value)
        if when.tzinfo is None:
            return None
        return max(0.0, (when.astimezone(timezone.utc) - now).total_seconds())
    except (ValueError, TypeError, OverflowError):
        return None


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class WikidataHttpAdapter:
    def __init__(
        self, client: httpx.AsyncClient, *, user_agent: str | None = None,
        request_timeout: float = 4.0, total_budget: float = 12.0, max_attempts: int = 3,
        monotonic=time.monotonic, sleep=asyncio.sleep, utcnow=_utcnow,
        jitter=random.uniform,
    ):
        self.client = client
        self.user_agent = (wikidata_user_agent() if user_agent is None
                           else validate_wikidata_user_agent(user_agent))
        if any(isinstance(v, bool) or not isinstance(v, (float, int)) or not math.isfinite(v) or v <= 0
               for v in (request_timeout, total_budget)):
            raise ValueError("timeouts and budget must be finite and positive")
        if type(max_attempts) is not int or not 1 <= max_attempts <= 5:
            raise ValueError("max_attempts must be between 1 and 5")
        self.request_timeout = request_timeout
        self.total_budget = total_budget
        self.max_attempts = max_attempts
        self.monotonic, self.sleep, self.utcnow, self.jitter = monotonic, sleep, utcnow, jitter

    async def fetch(self, place: OSMPlace) -> PlaceEnrichment:
        try:
            qid = _QID.validate_python(place.tags.get("wikidata"), strict=True)
        except ValidationError:
            raise WikidataProviderError("invalid_qid") from None
        params = {
            "action": "wbgetentities", "ids": qid, "props": "labels|descriptions|aliases|claims",
            "languages": "en|hi", "format": "json", "formatversion": "2",
        }
        deadline = self.monotonic() + self.total_budget
        last_error = None
        for attempt in range(self.max_attempts):
            remaining = deadline - self.monotonic()
            if remaining <= 0:
                break
            timeout = min(self.request_timeout, remaining)
            retry_delay = None
            try:
                count("http_attempts")
                with timed("trip.ai.batch.fetch.http", attempt=attempt + 1,
                           timeout_seconds=timeout) as timing:
                    response = await asyncio.wait_for(
                        self.client.get(ENDPOINT, params=params, headers={"User-Agent": self.user_agent},
                                        timeout=timeout, follow_redirects=False),
                        timeout=timeout,
                    )
                    timing["status"] = response.status_code
            except (httpx.TimeoutException, TimeoutError):
                last_error = WikidataProviderError("timeout")
            except httpx.DecodingError:
                raise WikidataProviderError("malformed_response") from None
            except httpx.TransportError:
                last_error = WikidataProviderError("connection")
            else:
                status = response.status_code
                if status in (429, 503, 500, 502, 504):
                    kind = "rate_limited" if status == 429 else "service_unavailable"
                    last_error = WikidataProviderError(kind, status_code=status)
                    retry_delay = _retry_after(response.headers.get("Retry-After"), self.utcnow())
                elif not 200 <= status < 300:
                    raise WikidataProviderError("http", status_code=status)
                else:
                    try:
                        payload = response.json()
                    except ValueError:
                        raise WikidataProviderError("malformed_response") from None
                    if not isinstance(payload, dict):
                        raise WikidataProviderError("malformed_response")
                    if "error" in payload or "errors" in payload:
                        error = payload.get("error")
                        errors = payload.get("errors")
                        maxlag = (isinstance(error, dict) and error.get("code") == "maxlag") or (
                            isinstance(errors, list) and bool(errors)
                            and all(isinstance(item, dict) and item.get("code") == "maxlag" for item in errors)
                        )
                        if maxlag:
                            last_error = WikidataProviderError("service_unavailable")
                            retry_delay = _retry_after(response.headers.get("Retry-After"), self.utcnow())
                        else:
                            raise WikidataProviderError("api")
                    else:
                        entities = payload.get("entities")
                        raw = entities.get(qid) if isinstance(entities, dict) else None
                        if (not isinstance(raw, dict) or raw.get("id") != qid
                                or ("missing" not in raw and raw.get("type") != "item")):
                            raise WikidataProviderError("malformed_response")
                        try:
                            result = parse_wikidata_response(
                                payload, place, retrieved_at=self.utcnow(), raise_on_malformed_identity=True,
                            )
                        except MalformedWikidataIdentity:
                            raise WikidataProviderError("malformed_response") from None
                        if result.status == "unavailable":
                            raise WikidataProviderError("malformed_response")
                        return result

            if attempt + 1 >= self.max_attempts:
                if self.monotonic() < deadline:
                    raise WikidataProviderError("attempts_exhausted", last_kind=last_error.kind,
                                                status_code=last_error.status_code)
                break
            base = min(2.0, 0.25 * 2**attempt)
            delay = max(base + self.jitter(0.0, base), retry_delay or 0.0)
            remaining = deadline - self.monotonic()
            if delay >= remaining:
                break
            with timed("trip.ai.batch.fetch.retry_wait", after_attempt=attempt + 1,
                       reason=last_error.kind, planned_seconds=delay):
                await self.sleep(delay)
        raise WikidataProviderError("budget_exhausted", last_kind=last_error.kind if last_error else None,
                                    status_code=last_error.status_code if last_error else None)
