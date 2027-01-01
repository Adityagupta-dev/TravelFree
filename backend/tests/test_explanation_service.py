import asyncio
from contextlib import closing
from datetime import datetime, timezone
import json
import sqlite3
import threading

import httpx
from app.itinerary_graph import ProviderAPIError
import pytest

from app import explanation_service as service, explanation_store as storage, itinerary_graph
from app.enrichment import PlaceEnrichment
from app.explanation_service import generate_trip_explanation
from app.explanation_store import (
    ExplanationInputs, ExplanationStore, ExplanationStoreUnavailable, StoredTripExplanationContext,
)
from app.itinerary_graph import ExplanationProviderError

pytestmark = pytest.mark.asyncio
NOW = datetime(2026, 12, 28, 12, tzinfo=timezone.utc)
GOOD = {"summary": "A coastal drive.", "stop_explanations": [
    {"stop_id": "way/2", "explanation": "Visit the fort."},
]}


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setenv("TRAVELFREE_LLM_ENABLED", "true")
    monkeypatch.setenv("TRAVELFREE_AI_DAILY_BUDGET", "5")
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setattr(storage, "_now", lambda: NOW)

    async def deny_http(*args, **kwargs):
        pytest.fail("Unexpected HTTP request")

    monkeypatch.setattr(httpx.AsyncClient, "send", deny_http)


@pytest.fixture
def store(tmp_path):
    db = ExplanationStore(tmp_path / "explanations.db")
    assert db.initialize()
    return db


@pytest.fixture
def snapshot(store):
    place = dict(stop_id="way/2", name="Fort", category="historical_attraction",
                 latitude=15.5, longitude=73.8)
    context = StoredTripExplanationContext(
        schema_version=1, origin="Mumbai", destination="Panaji", route_distance_km=500,
        route_duration_minutes=520, planning_warnings=["Check availability."],
        itinerary={"stops": [dict(**place, sequence=1, route_progress_km=20,
                                  detour_distance_km=-0.1, detour_duration_seconds=-30)]},
        fuel_stops=[dict(station=dict(**{**place, "stop_id": "node/3", "category": "fuel"}),
                         stop_kind="required", route_progress_km=30, detour_distance_km=0.25,
                         detour_duration_seconds=45, fuel_on_arrival_l=7.5,
                         refill_assumption="Full tank", reason="Keep reserve.")],
        selected_places=[dict(**place, osm_type="way", osm_id=2)],
    )
    return store.lookup(store.store(context, now=NOW), now=NOW)


class FakeModel:
    def __init__(self, output=GOOD):
        self.output = output
        self.calls = 0

    async def ainvoke(self, prompt):
        self.calls += 1
        self.context = json.loads(prompt.split("Trip context JSON:\n")[1])
        if isinstance(self.output, Exception):
            raise self.output
        return self.output


class WaitingModel:
    def __init__(self):
        self.started = asyncio.Event()
        self.finish = asyncio.Event()
        self.calls = 0

    async def ainvoke(self, prompt):
        self.calls += 1
        self.started.set()
        await self.finish.wait()
        return GOOD


def counts(store):
    with closing(sqlite3.connect(store.path)) as db:
        return db.execute(
            "SELECT (SELECT COALESCE(SUM(attempts), 0) FROM daily_generation_budget), "
            "(SELECT COUNT(*) FROM generation_leases), (SELECT COUNT(*) FROM explanation_cache)"
        ).fetchone()


async def test_real_graph_then_cache_without_model_or_quota(snapshot, store, monkeypatch):
    original = snapshot.model_dump_json()
    model = FakeModel()
    response = await generate_trip_explanation(snapshot, store, model_factory=lambda: model)
    assert response.status == "generated"
    assert response.ai_explanation.referenced_stop_ids == ["way/2"]
    assert model.context["itinerary"]["stops"][0]["detour_duration_seconds"] == -30
    assert model.context["fuel_stops"][0]["fuel_on_arrival_l"] == 7.5
    assert model.context["planning_warnings"] == snapshot.planning_warnings
    assert model.context["origin"] == snapshot.origin
    assert model.context["destination"] == snapshot.destination
    assert "place_enrichments" not in model.context
    assert snapshot.model_dump_json() == original
    monkeypatch.setenv("TRAVELFREE_AI_DAILY_BUDGET", "0")
    hit = await generate_trip_explanation(
        snapshot, store, model_factory=lambda: pytest.fail("Unexpected setup"),
    )
    assert hit.status == "cached" and hit.ai_explanation == response.ai_explanation
    assert model.calls == 1 and counts(store) == (1, 0, 1)


@pytest.mark.parametrize("status", ["matched", "unavailable", "ambiguous"])
async def test_selected_enrichment_and_client_lifetime(snapshot, store, status, monkeypatch):
    snapshot.selected_places[0].wikidata_id = "Q123"
    clients = []
    http_client = httpx.AsyncClient
    transport = httpx.MockTransport(lambda _: pytest.fail("HTTP"))
    monkeypatch.setattr(service.httpx, "AsyncClient", lambda: http_client(transport=transport))
    model = FakeModel()
    data = {"stop_id": "way/2", "status": status}
    if status == "matched":
        data.update(entity_id="Q123", matched_by="osm_wikidata_tag", evidence="corroborated", facts=[{
            "kind": "description", "value": "A coastal fort", "source": {
                "provider": "wikidata", "entity_id": "Q123", "retrieved_at": NOW,
                "revision_id": "42", "url": "https://www.wikidata.org/wiki/Q123",
            },
        }])

    async def enrich(places, client):
        assert not client.is_closed
        clients.append(client)
        assert [p.stop_id for p in places] == ["way/2"]
        assert places[0].tags == {"wikidata": "Q123"}
        return {"way/2": PlaceEnrichment.model_validate(data)}

    result = await generate_trip_explanation(snapshot, store, model_factory=lambda: model, enrich=enrich)
    assert clients[0].is_closed and result.status == "generated"
    if status == "matched":
        fact = model.context["place_enrichments"]["way/2"]["facts"][0]
        assert fact["source"]["revision_id"] == "42"
        assert fact["source"]["entity_id"] == "Q123"
    else:
        assert "place_enrichments" not in model.context
    assert counts(store) == (1, 0, int(status != "unavailable"))


async def test_disabled_and_unconfigured_and_setup_failure(snapshot, store, monkeypatch):
    monkeypatch.setenv("TRAVELFREE_LLM_ENABLED", "false")
    result = await generate_trip_explanation(snapshot, store, model_factory=lambda: pytest.fail("setup"))
    assert result.reason == "disabled"
    monkeypatch.setenv("TRAVELFREE_LLM_ENABLED", "true")
    result = await generate_trip_explanation(snapshot, store, model_factory=lambda: None)
    assert result.reason == "provider_not_configured"

    def fail():
        raise ExplanationProviderError("private details")

    result = await generate_trip_explanation(snapshot, store, model_factory=fail)
    assert result.reason == "provider_error"
    assert counts(store) == (0, 0, 0)


async def test_exhausted_budget_never_invokes(snapshot, store, monkeypatch):
    monkeypatch.setenv("TRAVELFREE_AI_DAILY_BUDGET", "0")
    model = FakeModel()
    result = await generate_trip_explanation(snapshot, store, model_factory=lambda: model)
    assert (result.status, result.reason) == ("rate_limited", "daily_budget_exhausted")
    assert model.calls == 0 and counts(store) == (0, 0, 0)


async def test_cache_filled_between_lookup_and_reservation(snapshot, store, monkeypatch):
    first = await generate_trip_explanation(snapshot, store, model_factory=FakeModel)
    monkeypatch.setattr(store, "lookup_explanation", lambda inputs: None)
    model = FakeModel()
    result = await generate_trip_explanation(snapshot, store, model_factory=lambda: model)
    assert result.status == "cached" and result.ai_explanation == first.ai_explanation
    assert model.calls == 0 and counts(store) == (1, 0, 1)


async def test_simultaneous_requests(snapshot, store):
    model = WaitingModel()
    task = asyncio.create_task(generate_trip_explanation(snapshot, store, model_factory=lambda: model))
    try:
        await asyncio.wait_for(model.started.wait(), 3)
        assert counts(store) == (1, 1, 0)
        other = await generate_trip_explanation(snapshot, store, model_factory=lambda: model)
        assert (other.status, other.reason) == ("unavailable", "generation_in_progress")
    finally:
        model.finish.set()
        response = await task
    assert response.status == "generated" and model.calls == 1
    assert counts(store) == (1, 0, 1)


def wrapped_rate_limit():
    error = ConnectionError("private details")
    error.__cause__ = ProviderAPIError(429)
    return error


@pytest.mark.parametrize("output,status,reason", [
    (ProviderAPIError(504), "unavailable", "provider_timeout"),
    (ProviderAPIError(401), "unavailable", "provider_authentication"),
    (ProviderAPIError(404), "unavailable", "invalid_model"),
    (ProviderAPIError(503), "unavailable", "provider_error"),
    (ProviderAPIError(), "unavailable", "invalid_provider_response"),
    (ProviderAPIError(429), "rate_limited", "provider_rate_limited"),
    (wrapped_rate_limit(), "rate_limited", "provider_rate_limited"),
    (httpx.ReadTimeout("private details"), "unavailable", "provider_timeout"),
    ({"summary": "Trip 42"}, "unavailable", "invalid_model_output"),
    ({"summary": "  "}, "unavailable", "invalid_model_output"),
    ({"extra": "private details"}, "unavailable", "invalid_model_output"),
    ({"summary": "Trip", "stop_explanations": [{"stop_id": "node/9", "explanation": "Wrong."}]},
     "unavailable", "invalid_model_output"),
])
async def test_failures_are_safe_and_charged(snapshot, store, output, status, reason, caplog):
    model = FakeModel(output)
    result = await generate_trip_explanation(snapshot, store, model_factory=lambda: model)
    assert (result.status, result.reason) == (status, reason)
    assert result.ai_explanation is None and model.calls == 1
    assert "private details" not in result.model_dump_json() + caplog.text
    assert counts(store) == (1, 0, 0)


async def test_application_deadline(snapshot, store, monkeypatch):
    monkeypatch.setattr(itinerary_graph, "MODEL_DEADLINE_SECONDS", 0.02)
    result = await generate_trip_explanation(snapshot, store, model_factory=WaitingModel)
    assert result.reason == "provider_timeout"
    assert counts(store) == (1, 0, 0)


async def test_external_cancellation_releases_before_propagating(snapshot, store):
    model = WaitingModel()
    task = asyncio.create_task(generate_trip_explanation(snapshot, store, model_factory=lambda: model))
    await asyncio.wait_for(model.started.wait(), 3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert counts(store) == (1, 0, 0)


async def test_cancellation_during_reservation(snapshot, store, monkeypatch):
    reserved, resume = threading.Event(), threading.Event()
    reserve = store.reserve_generation

    def paused(inputs):
        decision = reserve(inputs)
        reserved.set()
        assert resume.wait(timeout=5)
        return decision

    monkeypatch.setattr(store, "reserve_generation", paused)
    model = FakeModel()
    task = asyncio.create_task(generate_trip_explanation(snapshot, store, model_factory=lambda: model))
    assert await asyncio.to_thread(reserved.wait, 3)
    task.cancel()
    await asyncio.sleep(0)
    resume.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert model.calls == 0 and counts(store) == (1, 0, 0)


async def test_cancel_during_publication_waits_for_sqlite(snapshot, store, monkeypatch):
    started, resume = threading.Event(), threading.Event()
    publish = store.publish_explanation

    def paused(*args):
        started.set()
        assert resume.wait(timeout=5)
        return publish(*args)

    monkeypatch.setattr(store, "publish_explanation", paused)
    task = asyncio.create_task(generate_trip_explanation(snapshot, store, model_factory=FakeModel))
    assert await asyncio.to_thread(started.wait, 3)
    task.cancel()
    await asyncio.sleep(0)
    resume.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert counts(store) == (1, 0, 1)


async def test_cancel_with_storage_outage_preserves_cancellation(snapshot, store, monkeypatch, caplog):
    def fail(lease):
        raise ExplanationStoreUnavailable("private details")

    monkeypatch.setattr(store, "release_lease", fail)
    model = WaitingModel()
    task = asyncio.create_task(generate_trip_explanation(snapshot, store, model_factory=lambda: model))
    await asyncio.wait_for(model.started.wait(), 3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert "private details" not in caplog.text
    assert counts(store) == (1, 1, 0)
    monkeypatch.setattr(storage, "_now", lambda: NOW + storage.LEASE_TTL)
    result = await generate_trip_explanation(snapshot, store, model_factory=FakeModel)
    assert result.status == "generated" and counts(store) == (2, 0, 1)


async def test_expired_owner_cannot_return_or_publish(snapshot, store, monkeypatch):
    model = WaitingModel()
    task = asyncio.create_task(generate_trip_explanation(snapshot, store, model_factory=lambda: model))
    await asyncio.wait_for(model.started.wait(), 3)
    monkeypatch.setattr(storage, "_now", lambda: NOW + storage.LEASE_TTL)
    successor = store.reserve_generation(ExplanationInputs.from_snapshot(snapshot))
    model.finish.set()
    response = await task
    assert response.reason == "generation_lease_lost" and response.ai_explanation is None
    assert counts(store) == (2, 1, 0)
    assert store.release_lease(successor.lease)


@pytest.mark.parametrize("method", ["lookup_explanation", "reserve_generation", "publish_explanation"])
async def test_storage_failure(snapshot, store, monkeypatch, method):
    def fail(*args):
        raise ExplanationStoreUnavailable("private details")

    monkeypatch.setattr(store, method, fail)
    model = FakeModel()
    result = await generate_trip_explanation(snapshot, store, model_factory=lambda: model)
    assert result.reason == "storage_unavailable" and result.ai_explanation is None
    calls = int(method == "publish_explanation")
    assert model.calls == calls and counts(store) == (calls, 0, 0)


async def test_database_lock_fails_closed(snapshot, store, monkeypatch):
    monkeypatch.setattr(storage, "SQLITE_TIMEOUT", 0.01)
    model = FakeModel()
    with closing(sqlite3.connect(store.path)) as db:
        db.execute("BEGIN IMMEDIATE")
        response = await generate_trip_explanation(snapshot, store, model_factory=lambda: model)
    assert response.reason == "storage_unavailable" and model.calls == 0
    assert counts(store) == (0, 0, 0)


async def test_unexpected_programming_error_propagates(snapshot, store):
    with pytest.raises(RuntimeError, match="bug"):
        await generate_trip_explanation(snapshot, store, model_factory=lambda: FakeModel(RuntimeError("bug")))
    assert counts(store) == (1, 0, 0)


async def test_rejects_raw_data(snapshot, store):
    with pytest.raises(TypeError):
        await generate_trip_explanation(snapshot.model_dump(), store, model_factory=FakeModel)
    assert counts(store) == (0, 0, 0)
