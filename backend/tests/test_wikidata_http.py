from dataclasses import replace
import asyncio
import json
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

import httpx
import pytest

from app.places import OSMPlace
from app import latency
from app.wikidata_http import ENDPOINT, WikidataHttpAdapter, WikidataProviderError

NOW = datetime(2026, 12, 27, 12, tzinfo=timezone.utc)
AGENT = "TravelFree-test/1.0 (https://example.org/contact)"


@pytest.fixture
def place():
    return OSMPlace("way/123", "way", 123, "Example Fort", "historical_attraction",
                    18, 73, {"wikidata": "Q123"})


def success():
    return {"entities": {"Q123": {
        "id": "Q123", "type": "item",
        "labels": {"en": {"language": "en", "value": "Example Fort"}},
        "descriptions": {"en": {"language": "en", "value": "A fort"}},
    }}}


class Clock:
    def __init__(self):
        self.elapsed = 0.0
        self.sleeps = []

    def monotonic(self):
        return self.elapsed

    def utcnow(self):
        return NOW + timedelta(seconds=self.elapsed)

    async def sleep(self, delay):
        self.sleeps.append(delay)
        self.elapsed += delay


def adapter(client, clock, **options):
    return WikidataHttpAdapter(client, user_agent=AGENT, monotonic=clock.monotonic,
                               utcnow=clock.utcnow, sleep=clock.sleep, jitter=lambda a, b: 0, **options)


@pytest.mark.asyncio
async def test_success_request_and_parser_integration(place):
    requests = []
    def handle(request):
        requests.append(request)
        return httpx.Response(200, json=success())
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        result = await adapter(client, Clock()).fetch(place)
    assert len(requests) == 1
    request = requests[0]
    assert str(request.url).split("?")[0] == ENDPOINT
    assert dict(request.url.params) == {
        "action": "wbgetentities", "ids": "Q123", "props": "labels|descriptions|aliases|claims",
        "languages": "en|hi", "format": "json", "formatversion": "2",
    }
    assert request.headers["User-Agent"] == AGENT
    assert result.status == "matched" and result.evidence == "corroborated"
    assert result.facts[0].source.retrieved_at == NOW
    assert result.facts[0].value == "A fort"


@pytest.mark.asyncio
@pytest.mark.parametrize("qid", [None, "", "Q0", "Q123|Q456", "q123", " Q123"])
async def test_invalid_qid_never_requests(place, qid):
    def unexpected(request):
        pytest.fail("unexpected request")
    async with httpx.AsyncClient(transport=httpx.MockTransport(unexpected)) as client:
        with pytest.raises(WikidataProviderError) as error:
            await adapter(client, Clock()).fetch(replace(place, tags={"wikidata": qid}))
    assert error.value.kind == "invalid_qid"


@pytest.mark.asyncio
async def test_404_is_not_retried(place):
    clock = Clock()
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(404))) as client:
        with pytest.raises(WikidataProviderError) as error:
            await adapter(client, clock).fetch(place)
    assert (error.value.kind, error.value.status_code) == ("http", 404)
    assert not clock.sleeps


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [429, 500, 503])
async def test_retry_then_success(place, status):
    clock, calls = Clock(), []
    def handle(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(status, headers={"Retry-After": "2"})
        return httpx.Response(200, json=success())
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        result = await adapter(client, clock).fetch(place)
    assert result.status == "matched" and len(calls) == 2
    assert clock.sleeps == [2]
    assert result.facts[0].source.retrieved_at == NOW + timedelta(seconds=2)


@pytest.mark.asyncio
async def test_retry_after_http_date_and_budget(place):
    clock, calls = Clock(), []
    def handle(request):
        calls.append(request)
        return httpx.Response(503, headers={"Retry-After": format_datetime(NOW + timedelta(seconds=30), usegmt=True)})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(WikidataProviderError) as error:
            await adapter(client, clock, total_budget=5).fetch(place)
    assert error.value.kind == "budget_exhausted"
    assert error.value.last_kind == "service_unavailable"
    assert len(calls) == 1 and clock.sleeps == []


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["timeout", "connection"])
async def test_transport_failures_bounded(place, failure, monkeypatch, caplog):
    monkeypatch.setattr(latency.logger, "handlers", [caplog.handler])
    monkeypatch.setattr(latency.logger, "propagate", False)
    caplog.set_level("INFO", logger="app.latency")
    clock, calls = Clock(), []
    def handle(request):
        calls.append(request)
        if failure == "timeout":
            raise httpx.ReadTimeout("test", request=request)
        raise httpx.ConnectError("test", request=request)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(WikidataProviderError) as error:
            await adapter(client, clock).fetch(place)
    assert error.value.kind == "attempts_exhausted" and error.value.last_kind == failure
    assert len(calls) == 3 and clock.sleeps == [0.25, 0.5]
    events = [json.loads(r.getMessage()) for r in caplog.records if r.name == "app.latency"]
    attempts = [e for e in events if e["stage"] == "trip.ai.batch.fetch.http"]
    waits = [e for e in events if e["stage"] == "trip.ai.batch.fetch.retry_wait"]
    assert [e["attempt"] for e in attempts] == [1, 2, 3]
    assert [e["planned_seconds"] for e in waits] == clock.sleeps
    assert all(e["reason"] == failure for e in waits)
    assert AGENT not in json.dumps(events)


@pytest.mark.asyncio
async def test_maxlag_and_api_error(place):
    clock, calls = Clock(), []
    def handle(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(200, json={"error": {"code": "maxlag"}}, headers={"Retry-After": "1"})
        return httpx.Response(200, json=success())
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        assert (await adapter(client, clock).fetch(place)).status == "matched"
    assert clock.sleeps == [1]
    async with httpx.AsyncClient(transport=httpx.MockTransport(
        lambda r: httpx.Response(200, json={"error": {"code": "badvalue"}})
    )) as client:
        with pytest.raises(WikidataProviderError) as error:
            await adapter(client, clock).fetch(place)
    assert error.value.kind == "api"


@pytest.mark.asyncio
async def test_modern_api_errors_and_large_retry_after(place):
    clock = Clock()
    responses = iter([
        httpx.Response(200, json={"errors": [{"code": "maxlag"}]}),
        httpx.Response(429, headers={"Retry-After": "999999999999999999999"}),
    ])
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: next(responses))) as client:
        with pytest.raises(WikidataProviderError) as error:
            await adapter(client, clock).fetch(place)
    assert error.value.kind == "budget_exhausted" and error.value.last_kind == "rate_limited"
    assert clock.sleeps == [0.25]


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [
    [], {}, {"entities": []}, {"entities": {"Q123": None}},
    {"entities": {"Q123": {"id": "Q456", "type": "item"}}},
    {"entities": {"Q123": {"id": "Q123", "type": "property"}}},
])
async def test_malformed_entities_are_provider_errors(place, body):
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=body))) as client:
        with pytest.raises(WikidataProviderError) as error:
            await adapter(client, Clock()).fetch(place)
    assert error.value.kind == "malformed_response"


@pytest.mark.asyncio
async def test_malformed_json_and_missing_entity(place):
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, content=b"{"))) as client:
        with pytest.raises(WikidataProviderError) as error:
            await adapter(client, Clock()).fetch(place)
    assert error.value.kind == "malformed_response"
    missing = {"entities": {"Q123": {"id": "Q123", "missing": ""}}}
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=missing))) as client:
        assert (await adapter(client, Clock()).fetch(place)).status == "unmatched"


def test_user_agent_from_environment(monkeypatch):
    monkeypatch.delenv("TRAVELFREE_WIKIDATA_USER_AGENT", raising=False)
    with pytest.raises(ValueError, match="USER_AGENT"):
        WikidataHttpAdapter(None)
    monkeypatch.setenv("TRAVELFREE_WIKIDATA_USER_AGENT", AGENT)
    assert WikidataHttpAdapter(None).user_agent == AGENT


@pytest.mark.parametrize("options", [
    {"request_timeout": 0}, {"total_budget": float("inf")}, {"max_attempts": 0}, {"max_attempts": 6},
])
def test_invalid_retry_configuration_rejected(options):
    with pytest.raises(ValueError):
        WikidataHttpAdapter(None, user_agent=AGENT, **options)


@pytest.mark.asyncio
async def test_request_time_consumes_deadline_and_clips_timeout(place):
    clock, timeouts = Clock(), []
    def handle(request):
        timeouts.append(request.extensions["timeout"]["read"])
        clock.elapsed += 3.5 if len(timeouts) == 1 else 1.25
        return httpx.Response(503)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(WikidataProviderError) as error:
            await adapter(client, clock, total_budget=5).fetch(place)
    assert timeouts == [4.0, 1.25]
    assert clock.sleeps == [0.25]
    assert error.value.kind == "budget_exhausted"


@pytest.mark.asyncio
async def test_nonzero_jitter_is_injected(place):
    clock = Clock()
    calls = []
    def jitter(low, high):
        calls.append((low, high))
        return high / 2
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(500))) as client:
        provider = WikidataHttpAdapter(client, user_agent=AGENT, monotonic=clock.monotonic,
                                       sleep=clock.sleep, utcnow=clock.utcnow, jitter=jitter)
        with pytest.raises(WikidataProviderError) as error:
            await provider.fetch(place)
    assert error.value.kind == "attempts_exhausted"
    assert calls == [(0.0, 0.25), (0.0, 0.5)]
    assert clock.sleeps == [0.375, 0.75]


@pytest.mark.asyncio
async def test_decoding_error_is_typed(place):
    def handle(request):
        raise httpx.DecodingError("invalid encoding", request=request)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(WikidataProviderError) as error:
            await adapter(client, Clock()).fetch(place)
    assert error.value.kind == "malformed_response"


@pytest.mark.asyncio
async def test_malformed_identity_is_distinct_from_conflicting_identity(place):
    malformed = success()
    malformed["entities"]["Q123"]["claims"] = {"P625": [{"rank": "normal", "mainsnak": None}]}
    conflicting = success()
    conflicting["entities"]["Q123"]["labels"]["en"]["value"] = "Another Fort"
    responses = iter([malformed, conflicting])
    async with httpx.AsyncClient(transport=httpx.MockTransport(
        lambda r: httpx.Response(200, json=next(responses))
    )) as client:
        provider = adapter(client, Clock())
        with pytest.raises(WikidataProviderError) as error:
            await provider.fetch(place)
        assert error.value.kind == "malformed_response"
        result = await provider.fetch(place)
        assert result.status == "ambiguous" and result.evidence == "conflicting"


@pytest.mark.asyncio
async def test_cancellation_propagates(place):
    started = asyncio.Event()
    async def handle(request):
        started.set()
        await asyncio.Event().wait()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        task = asyncio.create_task(adapter(client, Clock()).fetch(place))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


@pytest.mark.parametrize("agent", ["TravelFree", "https://example.org/contact", "TravelFree/1.0 (no contact)", ""])
def test_user_agent_requires_identifier_and_contact(agent):
    with pytest.raises(ValueError):
        WikidataHttpAdapter(None, user_agent=agent)


def test_user_agent_accepts_email_syntax():
    agent = "TravelFree-test/1.0 (test@example.org)"
    assert WikidataHttpAdapter(None, user_agent=agent).user_agent == agent
