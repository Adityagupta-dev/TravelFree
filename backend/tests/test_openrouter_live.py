"""Explicit opt-in only. One synthetic endpoint request, isolated test budget, no OSM I/O."""
import os
from datetime import datetime, timezone
from time import perf_counter

import httpx
import pytest

from app import llm_provider, main
from app.config import load_backend_environment
from app.explanation_store import CONTEXT_VERSION, ExplanationStore, StoredTripExplanationContext
from app.schemas import ItineraryResult, TripExplanationResponse


@pytest.mark.skipif(os.getenv("TRAVELFREE_OPENROUTER_SMOKE") != "1", reason="Live OpenRouter opt-in required")
@pytest.mark.asyncio
async def test_live_explanation_endpoint(tmp_path, monkeypatch):
    load_backend_environment()
    if not os.getenv("OPENROUTER_API_KEY", "").strip():
        pytest.skip("Missing OpenRouter credential")
    monkeypatch.setenv("TRAVELFREE_EXPLANATION_CACHE", str(tmp_path / "smoke.sqlite3"))
    monkeypatch.setenv("TRAVELFREE_LLM_ENABLED", "true")
    monkeypatch.setenv("TRAVELFREE_AI_DAILY_BUDGET", "1")
    # Deliberately independent of any generic router selected in the developer's .env.
    model_id = os.getenv("TRAVELFREE_SMOKE_MODEL", llm_provider.DEFAULT_MODEL)
    monkeypatch.setenv("OPENROUTER_MODEL", model_id)
    model = llm_provider.get_explanation_model()
    store = ExplanationStore()
    assert store.initialize()
    snapshot = StoredTripExplanationContext(
        schema_version=CONTEXT_VERSION, origin="Example start", destination="Example finish",
        route_distance_km=10.0, route_duration_minutes=15.0, itinerary=ItineraryResult(),
        fuel_stops=[], planning_warnings=[], selected_places=[], fuel_plan_status="not_required",
        itinerary_status="no_candidates", validation_status="valid", places_discovery_status="available",
    )
    reference = store.store(snapshot, now=datetime.now(timezone.utc))
    generate = main.generate_trip_explanation

    async def observe(snapshot, store):
        return await generate(snapshot, store, model_factory=lambda: model)

    monkeypatch.setattr(main, "generate_trip_explanation", observe)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test") as client:
        start = perf_counter()
        response = await client.post("/api/trip/explanation", json={"explanation_context_id": reference})
        duration = perf_counter() - start
    outcome = TripExplanationResponse.model_validate_json(response.content)
    print(f"model={model.model} reported={model.reported_model} seconds={duration:.3f} "
          f"status={outcome.status} reason={outcome.reason}")
    if outcome.status != "generated" or not outcome.ai_explanation or not outcome.ai_explanation.summary.strip():
        pytest.fail("No verified live explanation", pytrace=False)
