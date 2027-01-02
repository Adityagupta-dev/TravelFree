from collections import Counter
import asyncio
from dataclasses import replace
from datetime import datetime, timezone, timedelta
import sqlite3
import json
from pathlib import Path

import httpx
from app.itinerary_graph import ProviderAPIError
import pytest
import pytest_asyncio

from app import main, place_discovery, places as places_service, trip_planning
from app import explanation_service as service, itinerary_graph, latency
from app.explanation_store import ExplanationStore, ExplanationStoreUnavailable, StoredTripExplanationContext
from app.fuel import FuelResult, FuelStopRecommendation, SequentialFuelPlan
from app.places import (
    OSMPlace,
    OverpassMalformedResponseError,
    OverpassUnavailableError,
)
from app.routing import (
    OrderedRoute,
    RouteTableResult,
    RouteTableWaypoint,
    RoutingMalformedResponseError,
    RoutingUnavailableError,
    UnsupportedLocationError,
)
from app.trip_planning import TripPlanningResult
from app.schemas import CombinedRouteGeometry, ItineraryResult, ItineraryStop


def measured_route(points, distances, seconds=30000):
    geometry = CombinedRouteGeometry(type="LineString", coordinates=points)
    return OrderedRoute(distances, seconds, geometry)


GEOMETRY = {
    "type": "LineString",
    "coordinates": [[72.8777, 19.0760], [73.8278, 15.4909]],
}
ROUTE = {
    "distance_km": 541.0,
    "duration_minutes": 500.0,
    "duration_seconds": 30000.0,
    "geometry": GEOMETRY,
    "waypoints": [],
}


def place(osm_id: int, fraction: float, category: str = "fuel") -> OSMPlace:
    return OSMPlace(
        stop_id=f"node/{osm_id}",
        osm_type="node",
        osm_id=osm_id,
        name=f"Place {osm_id}",
        category=category,
        latitude=19.0760 + (15.4909 - 19.0760) * fraction,
        longitude=72.8777 + (73.8278 - 72.8777) * fraction,
        tags={},
    )


def recommendation(station: OSMPlace, kind: str, detour: float):
    return FuelStopRecommendation(
        station=station,
        stop_kind=kind,
        route_progress_km=120.0,
        detour_distance_km=detour,
        detour_duration_seconds=90.0,
        fuel_on_arrival_l=8.5,
        refill_assumption="MVP assumption: refill to tank capacity.",
        reason=f"{kind} stop test reason.",
    )


def result(places=(), recommendations=(), orchestration_warnings=(), planner_warnings=()):
    return TripPlanningResult(
        route=ROUTE,
        places=tuple(places),
        fuel_calculation=FuelResult(100.0, 27.05, 19.55),
        fuel_plan=SequentialFuelPlan(tuple(recommendations), tuple(planner_warnings)),
        warnings=tuple(orchestration_warnings),
        evaluated_station_ids=(),
    )


def request_body():
    return {
        "origin": "Mumbai",
        "destination": "Panaji",
        "vehicle": {
            "mileage_kmpl": 20,
            "tank_capacity_l": 50,
            "current_fuel_l": 10,
        },
    }


@pytest_asyncio.fixture
async def client():
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=main.app), base_url="http://test"
    ) as test_client:
        yield test_client


@pytest.fixture(autouse=True)
def disable_live_ai_by_default(monkeypatch, tmp_path):
    """Use a private database and pass test doubles through the real service boundary."""
    monkeypatch.setenv("TRAVELFREE_EXPLANATION_CACHE", str(tmp_path / "contexts.sqlite"))
    monkeypatch.setenv("TRAVELFREE_AI_DAILY_BUDGET", "5")

    async def generate(snapshot, store):
        return await service.generate_trip_explanation(
            snapshot, store, model_factory=service.get_explanation_model,
            enrich=service.enrich_selected_places,
        )

    monkeypatch.setattr(main, "generate_trip_explanation", generate)
    monkeypatch.setattr(service, "get_explanation_model", lambda: pytest.fail("Unexpected model setup"))
    monkeypatch.setenv("TRAVELFREE_LLM_ENABLED", "false")
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)


@pytest.mark.asyncio
async def test_complete_response_maps_required_optional_stops_and_signed_detour(monkeypatch, client):
    first = place(1, 0.3)
    second = place(2, 0.7)
    planned = result(
        places=[first, second],
        recommendations=[
            replace(recommendation(first, "required", -0.61), detour_duration_seconds=-12),
            recommendation(second, "optional", 2.4),
        ],
        orchestration_warnings=["candidate warning"],
        planner_warnings=["planner warning"],
    )
    monkeypatch.setattr(main, "run_trip_planning", lambda request: _return(planned))

    response = await client.post("/api/trip/plan", json=request_body())

    assert response.status_code == 200
    payload = response.json()
    assert payload["places_discovery_status"] == "available"
    assert payload["combined_route_status"] == "not_assessed"
    assert payload["route"]["distance_km"] == 541.0
    assert payload["route"]["duration_minutes"] == 500.0
    assert payload["fuel_analysis"]["safe_range_km"] == 100.0
    assert payload["fuel_analysis"]["estimated_fuel_required_l"] == 27.05
    assert payload["fuel_analysis"]["additional_fuel_required_l"] == 19.55
    stops = payload["fuel_analysis"]["recommended_stops"]
    assert [stop["stop_kind"] for stop in stops] == ["required", "optional"]
    assert stops[0]["station"]["stop_id"] == "node/1"
    assert stops[0]["station"]["name"] == "Place 1"
    assert stops[0]["detour_distance_km"] == -0.61
    assert stops[0]["detour_duration_seconds"] == -12
    assert stops[0]["fuel_on_arrival_l"] == 8.5
    assert [s["arrival_basis"] for s in stops] == ["fuel_only", "fuel_only"]
    assert stops[0]["refill_assumption"] == "MVP assumption: refill to tank capacity."
    assert stops[0]["reason"] == "required stop test reason."
    assert [place["stop_id"] for place in payload["places"]] == ["node/1", "node/2"]
    assert "planner warning" in payload["warnings"]
    assert "candidate warning" in payload["warnings"]
    assert payload["itinerary"] == {"summary": "", "stops": []}


@pytest.mark.asyncio
async def test_api_response_preserves_itinerary_stop_metadata(monkeypatch, client):
    planned = replace(
        result(),
        itinerary=ItineraryResult(
            summary="One measured stop.",
            stops=[
                ItineraryStop(
                    stop_id="node/45",
                    name="Old Fort",
                    category="historical_attraction",
                    latitude=18.0,
                    longitude=73.0,
                    sequence=1,
                    route_progress_km=100,
                    detour_distance_km=2,
                    detour_duration_seconds=120,
                    metadata={"historic": "fort", "description": "Coastal landmark"},
                )
            ],
        ),
    )
    monkeypatch.setattr(main, "run_trip_planning", lambda request: _return(planned))

    response = await client.post("/api/trip/plan", json=request_body())

    assert response.status_code == 200
    assert response.json()["itinerary"]["stops"][0]["metadata"] == {
        "historic": "fort",
        "description": "Coastal landmark",
    }


@pytest.mark.parametrize("category", ["fuel", "restaurant", "cafe", "viewpoint"])
@pytest.mark.asyncio
async def test_response_places_are_capped_and_distributed_across_route(monkeypatch, client, category):
    places = [place(index + 1, index / 119, category) for index in range(120)]
    monkeypatch.setattr(main, "run_trip_planning", lambda request: _return(result(places=places)))

    response = await client.post("/api/trip/plan", json=request_body())
    returned = response.json()["places"]
    ids = [int(item["stop_id"].split("/")[1]) for item in returned]

    assert response.status_code == 200
    assert len(returned) == 100
    assert ids[0] == 1
    assert ids[-1] == 120
    gaps = [right - left for left, right in zip(ids, ids[1:])]
    assert set(gaps) <= {1, 2}
    assert all(item["category"] == category for item in returned)


@pytest.mark.asyncio
async def test_fewer_than_100_places_are_all_returned(monkeypatch, client):
    places = [place(1, 0.1), place(2, 0.5, "restaurant"), place(3, 0.9, "viewpoint")]
    places.append(places[0])
    monkeypatch.setattr(main, "run_trip_planning", lambda request: _return(result(places=places)))
    response = await client.post("/api/trip/plan", json=request_body())
    assert [item["stop_id"] for item in response.json()["places"]] == [
        "node/1", "node/2", "node/3"
    ]


@pytest.mark.asyncio
async def test_no_discovered_places_returns_empty_list(monkeypatch, client):
    monkeypatch.setattr(main, "run_trip_planning", lambda request: _return(result()))
    response = await client.post("/api/trip/plan", json=request_body())
    assert response.status_code == 200
    assert response.json()["places"] == []
    assert response.json()["places_discovery_status"] == "available"


async def explain(client, plan):
    assert plan.status_code == 200 and plan.json()["ai_explanation"] is None
    reference = plan.json()["explanation_context_id"]
    assert len(reference) == 43
    return await client.post("/api/trip/explanation", json={"explanation_context_id": reference})


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", ["true", "false"])
async def test_plan_never_calls_explanation_or_providers(monkeypatch, client, enabled, caplog):
    monkeypatch.setattr(latency.logger, "handlers", [caplog.handler])
    monkeypatch.setattr(latency.logger, "propagate", False)
    monkeypatch.setenv("TRAVELFREE_LLM_ENABLED", enabled)
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    planned = enrichment_plan()
    monkeypatch.setattr(main, "run_trip_planning", lambda request: _return(planned))

    def forbidden(*args, **kwargs):
        pytest.fail("Unexpected explanation or provider work")

    monkeypatch.setattr(main, "generate_trip_explanation", forbidden)
    monkeypatch.setattr(service.httpx, "AsyncClient", forbidden)
    monkeypatch.setattr(service, "enrich_selected_places", forbidden)
    monkeypatch.setattr(service, "get_explanation_model", forbidden)
    response = await client.post("/api/trip/plan", json=request_body())
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    data = response.json()
    reference = data.pop("explanation_context_id")
    assert reference and reference not in caplog.text
    assert data == main._build_trip_response(planned).model_dump(mode="json", exclude={"explanation_context_id"})
    events = [json.loads(r.getMessage()) for r in caplog.records if r.name == "app.latency"]
    assert [e["stage"] for e in events] == ["trip.snapshot", "trip"]
    assert events[0]["stored"] and events[-1]["operation"] == "plan"
    assert events[-1]["http_attempts"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["init", "write", "sqlite", "invalid_snapshot", "unsafe_path"])
async def test_snapshot_failure_keeps_plan(monkeypatch, client, failure, tmp_path):
    planned = enrichment_plan()

    def fail(*args, **kwargs):
        if failure == "sqlite":
            raise sqlite3.OperationalError("private")
        raise ExplanationStoreUnavailable("private")

    if failure == "init":
        monkeypatch.setattr(ExplanationStore, "initialize", lambda self: False)
    elif failure == "unsafe_path":
        monkeypatch.setenv("TRAVELFREE_ENRICHMENT_CACHE", str(tmp_path / "contexts.sqlite"))
    elif failure == "invalid_snapshot":
        planned = replace(planned, places=())
    else:
        monkeypatch.setattr(ExplanationStore, "store", fail)
    monkeypatch.setattr(main, "run_trip_planning", lambda request: _return(planned))
    response = await client.post("/api/trip/plan", json=request_body())
    assert response.status_code == 200
    assert response.json() == main._build_trip_response(planned).model_dump(mode="json")
    assert response.json()["explanation_context_id"] is None


@pytest.mark.asyncio
async def test_explanation_from_snapshot_then_cached(monkeypatch, client, caplog):
    monkeypatch.setattr(latency.logger, "handlers", [caplog.handler])
    monkeypatch.setattr(latency.logger, "propagate", False)
    monkeypatch.setenv("TRAVELFREE_LLM_ENABLED", "true")
    station = place(7, 0.5)
    planned = result([station], [recommendation(station, "required", -0.61)])
    monkeypatch.setattr(main, "run_trip_planning", lambda request: _return(planned))
    plan = await client.post("/api/trip/plan", json=request_body())
    monkeypatch.setattr(main, "run_trip_planning", lambda request: pytest.fail("Replanning"))
    model = CapturingExplanation()
    monkeypatch.setattr(service, "get_explanation_model", lambda: model)
    first = await explain(client, plan)
    second = await explain(client, plan)
    assert first.status_code == second.status_code == 200
    assert first.json()["status"] == "generated" and second.json()["status"] == "cached"
    assert first.json()["ai_explanation"] == second.json()["ai_explanation"]
    assert first.headers["cache-control"] == "no-store"
    assert len(model.prompts) == 1
    context = json.loads(model.prompts[0].split("Trip context JSON:\n")[1])
    assert context["origin"] == "Mumbai" and context["destination"] == "Panaji"
    assert context["fuel_stops"] == plan.json()["fuel_analysis"]["recommended_stops"]
    assert plan.json()["explanation_context_id"] not in caplog.text
    events = [json.loads(r.getMessage()) for r in caplog.records if r.name == "app.latency"]
    assert [e["hit"] for e in events if e["stage"] == "trip.ai.cache_lookup"] == [False, True]
    for stage in ("trip.ai.reservation", "trip.ai.graph.model", "trip.ai.publication"):
        assert sum(e["stage"] == stage for e in events) == 1


@pytest.mark.asyncio
async def test_expired_and_unknown_are_indistinguishable(monkeypatch, client):
    store = ExplanationStore()
    assert store.initialize()
    snapshot = StoredTripExplanationContext.from_plan(
        main.TripPlanRequest(**request_body()), main._build_trip_response(result()), (),
    )
    expired = store.store(snapshot, now=datetime.now(timezone.utc) - timedelta(hours=1))
    monkeypatch.setattr(main, "generate_trip_explanation", lambda *a: pytest.fail("Unexpected service"))
    responses = [await client.post("/api/trip/explanation", json={"explanation_context_id": ref})
                 for ref in (expired, "Z" * 43)]
    assert all(r.status_code == 404 for r in responses)
    assert responses[0].json() == responses[1].json() == {
        "status": "invalid", "reason": "context_unavailable", "ai_explanation": None,
        "retry_after_seconds": None,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["itinerary", "fuel_stops", "places", "place_enrichments", "prompt"])
async def test_rejects_untrusted_explanation_inputs(client, monkeypatch, field):
    monkeypatch.setattr(main, "_resolve_snapshot", lambda *a: pytest.fail("Unexpected lookup"))
    reference = "A" * 43
    for body in ({"explanation_context_id": reference, field: "private"}, {},
                 {"explanation_context_id": "private"}, {"explanation_context_id": 42}):
        response = await client.post("/api/trip/explanation", json=body)
        assert response.status_code == 422 and response.json()["reason"] == "context_invalid"
        assert "private" not in response.text and reference not in response.text


@pytest.mark.asyncio
async def test_lookup_storage_error(client, monkeypatch):
    def fail(*args, **kwargs):
        raise ExplanationStoreUnavailable("private")

    monkeypatch.setattr(ExplanationStore, "lookup", fail)
    response = await client.post("/api/trip/explanation", json={"explanation_context_id": "A" * 43})
    assert response.status_code == 503 and response.json()["reason"] == "storage_unavailable"
    assert "private" not in response.text


@pytest.mark.asyncio
async def test_budget_and_disabled_statuses(client, monkeypatch):
    monkeypatch.setattr(main, "run_trip_planning", lambda request: _return(result()))
    plan = await client.post("/api/trip/plan", json=request_body())
    response = await explain(client, plan)
    assert response.status_code == 503 and response.json()["reason"] == "disabled"
    monkeypatch.setenv("TRAVELFREE_LLM_ENABLED", "true")
    monkeypatch.setenv("TRAVELFREE_AI_DAILY_BUDGET", "0")
    model = CapturingExplanation()
    monkeypatch.setattr(service, "get_explanation_model", lambda: model)
    response = await explain(client, plan)
    assert response.status_code == 429 and response.json()["status"] == "rate_limited"
    assert response.json()["reason"] == "daily_budget_exhausted" and not model.prompts


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [KeyError("bug"), AttributeError("bug"), TypeError("bug")])
async def test_unexpected_ai_integration_errors_propagate(monkeypatch, client, error):
    monkeypatch.setenv("TRAVELFREE_LLM_ENABLED", "true")
    monkeypatch.setattr(main, "run_trip_planning", lambda request: _return(result()))
    monkeypatch.setattr(service, "get_explanation_model", lambda: CapturingExplanation(error))
    plan = await client.post("/api/trip/plan", json=request_body())
    with pytest.raises(type(error), match="bug"):
        await explain(client, plan)


@pytest.mark.asyncio
@pytest.mark.parametrize("current_fuel", [10, 50])
async def test_unavailable_discovery_returns_explicit_partial_response(monkeypatch, client, current_fuel):
    monkeypatch.delenv("TRAVELFREE_OSM_DATABASE", raising=False)
    monkeypatch.setenv("TRAVELFREE_OVERPASS_FALLBACK", "true")
    async def route(*args):
        return {**ROUTE, "waypoints": None}

    async def unavailable(*args):
        raise OverpassUnavailableError("Overpass request timed out.")

    async def unexpected_table(*args):
        pytest.fail("No station table request expected")

    monkeypatch.setattr(trip_planning, "get_route", route)
    monkeypatch.setattr(places_service, "fetch_overpass", unavailable)
    monkeypatch.setattr(trip_planning, "get_route_table", unexpected_table)
    body = request_body()
    body["vehicle"]["current_fuel_l"] = current_fuel
    response = await client.post("/api/trip/plan", json=body)
    assert response.status_code == 200
    payload = response.json()
    assert payload["places_discovery_status"] == "unavailable"
    assert payload["combined_route_status"] == "not_assessed"
    assert payload["route"]["distance_km"] == 541.0
    assert payload["fuel_analysis"]["estimated_fuel_required_l"] == pytest.approx(541 / 20)
    assert payload["places"] == []
    assert payload["fuel_analysis"]["recommended_stops"] == []
    assert any("Place discovery is unavailable" in warning for warning in payload["warnings"])
    assert any("does not establish" in warning for warning in payload["warnings"]) == (current_fuel == 10)


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [{}, {"elements": None}, {"elements": [None]}])
async def test_malformed_overpass_structure_returns_502(monkeypatch, client, payload):
    monkeypatch.delenv("TRAVELFREE_OSM_DATABASE", raising=False)
    monkeypatch.setenv("TRAVELFREE_OVERPASS_FALLBACK", "true")
    async def route(*args):
        return {**ROUTE, "waypoints": None}

    async def malformed(*args):
        return payload

    monkeypatch.setattr(trip_planning, "get_route", route)
    monkeypatch.setattr(places_service, "fetch_overpass", malformed)
    response = await client.post("/api/trip/plan", json=request_body())
    assert response.status_code == 502
    assert "Overpass" in response.json()["detail"]


@pytest.mark.parametrize(
    ("error", "status"),
    [
        (UnsupportedLocationError("unsupported"), 422),
        (RoutingUnavailableError("OSRM unavailable"), 503),
        (RoutingMalformedResponseError("OSRM malformed"), 502),
        (OverpassUnavailableError("Overpass unavailable"), 503),
        (OverpassMalformedResponseError("Overpass malformed"), 502),
    ],
)
@pytest.mark.asyncio
async def test_provider_errors_map_to_http_status(monkeypatch, client, error, status):
    async def fail(request):
        raise error

    monkeypatch.setattr(main, "run_trip_planning", fail)
    response = await client.post("/api/trip/plan", json=request_body())
    assert response.status_code == status
    if status == 422:
        assert response.json()["detail"] == str(error)
    else:
        assert str(error) not in response.json()["detail"]
        assert response.json()["detail"].startswith(("OSRM", "Overpass"))


@pytest.mark.asyncio
async def test_existing_request_validation_and_health_route_remain(monkeypatch, client):
    response = await client.post("/api/trip/plan", json={"origin": " ", "destination": "Panaji"})
    assert response.status_code == 422
    health = await client.get("/api/health")
    assert health.status_code == 200
    assert health.json()["status"] == "ok"


@pytest.mark.asyncio
async def test_cors_allows_local_frontend_preflight_and_response(client):
    origin = "http://localhost:5173"
    preflight = await client.options(
        "/api/trip/plan",
        headers={
            "Origin": origin,
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type",
        },
    )
    assert preflight.status_code == 200
    assert preflight.headers["access-control-allow-origin"] == origin
    assert "POST" in preflight.headers["access-control-allow-methods"]
    assert "content-type" in preflight.headers["access-control-allow-headers"].lower()
    response = await client.get("/api/health", headers={"Origin": origin})
    assert response.headers["access-control-allow-origin"] == origin


@pytest.mark.asyncio
async def test_api_uses_v3_database_returns_new_categories_and_preserves_fuel(
    monkeypatch, client,
):
    download_dir = Path.home() / "Downloads"
    v2_path = download_dir / "travelfree-western-zone-v2.sqlite"
    v3_path = download_dir / "travelfree-western-zone-v3.sqlite"
    route_path = download_dir / "mumbai-panaji.json"
    if not all(path.is_file() for path in (v2_path, v3_path, route_path)):
        pytest.skip("Western Zone integration assets are not available in Downloads")

    route_document = json.loads(route_path.read_text(encoding="utf-8-sig"))
    geometry = route_document.get("geometry", route_document)
    route_distance_km = 541.124
    captured_database_paths = []
    preselection_counts = []
    real_open_database = place_discovery.open_database
    real_discover_places = place_discovery.discover_places

    def capture_database_path(path):
        captured_database_paths.append(Path(path).resolve())
        return real_open_database(path)

    async def capture_discovered_counts(route_geometry):
        places = await real_discover_places(route_geometry)
        counts = Counter(place.category for place in places)
        preselection_counts.append({
            category: counts[category]
            for category in (
                "fuel", "restaurant", "cafe", "viewpoint", "historical_attraction",
                "natural_attraction", "tourist_attraction",
            )
        })
        return places

    async def mocked_route(*_args):
        return {
            "distance_km": route_distance_km,
            "duration_minutes": 500.0,
            "duration_seconds": 30000.0,
            "geometry": geometry,
            "waypoints": None,
        }

    async def mocked_table(coordinates, sources, destinations):
        coordinate_count = len(coordinates)

        def progress(coordinate_index):
            return route_distance_km * coordinate_index / (coordinate_count - 1)

        distances = tuple(tuple(
            max(0.0, progress(destination) - progress(source))
            if destination >= source else None
            for destination in destinations
        ) for source in sources)
        durations = tuple(tuple(
            None if distances[row][column] is None else distances[row][column] * 60
            for column in range(len(destinations))
        ) for row in range(len(sources)))
        return RouteTableResult(
            distances_km=distances,
            durations_seconds=durations,
            sources=tuple(RouteTableWaypoint(tuple(coordinates[index]), 0.0) for index in sources),
            destinations=tuple(RouteTableWaypoint(tuple(coordinates[index]), 0.0)
                               for index in destinations),
        )

    monkeypatch.setattr(place_discovery, "open_database", capture_database_path)
    monkeypatch.setattr(
        place_discovery.overpass,
        "discover_places",
        lambda *_args: pytest.fail("Unexpected Overpass HTTP fallback"),
    )
    monkeypatch.setattr(trip_planning, "discover_places", capture_discovered_counts)

    async def mock_ordered(coordinates):
        return measured_route(coordinates, (20.0,) * (len(coordinates) - 1))

    monkeypatch.setattr(trip_planning, "get_ordered_route", mock_ordered)
    monkeypatch.setattr(trip_planning, "get_route", mocked_route)
    monkeypatch.setattr(trip_planning, "get_route_table", mocked_table)
    monkeypatch.setenv(place_discovery.DATABASE_ENV, str(v3_path))
    monkeypatch.setenv(place_discovery.FALLBACK_ENV, "false")

    v3_response = await client.post("/api/trip/plan", json=request_body())

    assert v3_response.status_code == 200
    v3_payload = v3_response.json()
    assert v3_payload["places_discovery_status"] == "available"
    assert preselection_counts[0] == {
        "fuel": 156,
        "restaurant": 774,
        "cafe": 325,
        "viewpoint": 24,
        "historical_attraction": 10,
        "natural_attraction": 0,
        "tourist_attraction": 30,
    }
    assert sum(preselection_counts[0].values()) == 1319
    assert captured_database_paths[0] == v3_path.resolve()
    assert len(v3_payload["places"]) == 100
    response_counts = Counter(place["category"] for place in v3_payload["places"])
    assert response_counts["historical_attraction"] == 10
    assert response_counts["tourist_attraction"] == 18
    assert response_counts["natural_attraction"] == 0

    monkeypatch.setenv(place_discovery.DATABASE_ENV, str(v2_path))
    v2_response = await client.post("/api/trip/plan", json=request_body())

    assert v2_response.status_code == 200
    assert captured_database_paths[1] == v2_path.resolve()
    assert v2_response.json()["places_discovery_status"] == "available"
    assert v3_payload["fuel_analysis"] == v2_response.json()["fuel_analysis"]


@pytest.mark.asyncio
async def test_cors_rejects_unknown_origin(client):
    response = await client.options(
        "/api/trip/plan",
        headers={
            "Origin": "https://example.com",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type",
        },
    )
    assert response.status_code == 400
    assert "access-control-allow-origin" not in response.headers


async def _return(value):
    return value


def enrichment_plan():
    places = tuple(
        replace(place(i, i / 10, "historical_attraction"), tags={"wikidata": f"Q{100 + i}"})
        for i in (1, 2, 3, 4)
    )
    stops = [
        ItineraryStop(
            stop_id=p.stop_id, name=p.name, category=p.category,
            latitude=p.latitude, longitude=p.longitude, sequence=index,
            route_progress_km=index * 50,
        )
        for index, p in enumerate(places[:3], 1)
    ]
    return replace(result(places=places), itinerary=ItineraryResult(stops=stops))


@pytest.fixture
def enrichment_env(tmp_path, monkeypatch):
    monkeypatch.setenv("TRAVELFREE_LLM_ENABLED", "true")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.setenv("TRAVELFREE_WIKIDATA_USER_AGENT", "TravelFree/0.1 (test@example.org)")
    monkeypatch.setenv("TRAVELFREE_ENRICHMENT_CACHE", str(tmp_path / "enrichment.sqlite3"))
    monkeypatch.delenv("TRAVELFREE_OSM_DATABASE", raising=False)


class CapturingExplanation:
    def __init__(self, error=None):
        self.prompts = []
        self.error = error

    async def ainvoke(self, prompt):
        self.prompts.append(prompt)
        if self.error:
            raise self.error
        return {"summary": "The itinerary includes historical stops."}


def install_enrichment_transport(monkeypatch, planned, handler):
    clients = []
    http_client = httpx.AsyncClient

    def make_client():
        instance = http_client(transport=httpx.MockTransport(handler))
        clients.append(instance)
        return instance

    monkeypatch.setattr(service.httpx, "AsyncClient", make_client)
    monkeypatch.setattr(main, "run_trip_planning", lambda request: _return(planned))
    return clients


@pytest.mark.asyncio
async def test_no_eligible_selected_places_creates_no_client(monkeypatch, client, enrichment_env):
    planned = enrichment_plan()
    planned = replace(planned, places=tuple(
        replace(p, tags={"wikidata": "invalid"}) for p in planned.places
    ))
    monkeypatch.setattr(main, "run_trip_planning", lambda request: _return(planned))
    monkeypatch.setattr(service, "get_explanation_model", lambda: CapturingExplanation())
    monkeypatch.setattr(service.httpx, "AsyncClient", lambda: pytest.fail("HTTP client created"))
    monkeypatch.setattr(service, "enrich_selected_places", lambda *a: pytest.fail("enrichment called"))
    response = await explain(client, await client.post("/api/trip/plan", json=request_body()))
    assert response.status_code == 200 and response.json()["ai_explanation"] is not None


@pytest.mark.asyncio
async def test_selected_enrichment_reaches_graph_without_changing_plan(
    monkeypatch, client, enrichment_env,
):
    planned = enrichment_plan()
    calls = []
    received = []
    model = CapturingExplanation()
    real_enrich = service.enrich_selected_places

    async def capture(places, http_client):
        received.extend(places)
        return await real_enrich(places, http_client)

    def handler(request):
        qid = request.url.params["ids"]
        calls.append(qid)
        if qid == "Q102":
            return httpx.Response(404)
        if qid == "Q103":
            return httpx.Response(200, json={"entities": {qid: {"id": qid, "missing": ""}}})
        return httpx.Response(200, json={"entities": {qid: {
            "id": qid, "type": "item", "lastrevid": 456,
            "labels": {"en": {"language": "en", "value": "Place 1"}},
            "descriptions": {"en": {"language": "en", "value": "A coastal fort"}},
        }}})

    clients = install_enrichment_transport(monkeypatch, planned, handler)
    monkeypatch.setattr(service, "enrich_selected_places", capture)
    monkeypatch.setattr(service, "get_explanation_model", lambda: model)
    response = await client.post("/api/trip/plan", json=request_body())
    assert response.status_code == 200
    assert not received and not calls
    generated = await explain(client, response)
    assert received == list(planned.places[:3])
    assert len(received) == 3 and calls == ["Q101", "Q102", "Q103"]
    assert len(clients) == 1 and clients[0].is_closed
    data = json.loads(model.prompts[0].split("Trip context JSON:\n", 1)[1])
    assert set(data["place_enrichments"]) == {"node/1"}
    assert data["place_enrichments"]["node/1"]["facts"][0]["value"] == "A coastal fort"
    assert data["place_enrichments"]["node/1"]["facts"][0]["source"]["entity_id"] == "Q101"
    assert [s["stop_id"] for s in response.json()["itinerary"]["stops"]] == [
        "node/1", "node/2", "node/3",
    ]
    assert response.json()["route"]["distance_km"] == planned.route["distance_km"]
    assert generated.json()["ai_explanation"] is not None


@pytest.mark.asyncio
async def test_trip_latency_cold_warm_and_timeout(monkeypatch, client, enrichment_env, caplog):
    monkeypatch.setattr(latency.logger, "handlers", [caplog.handler])
    monkeypatch.setattr(latency.logger, "propagate", False)
    calls = []

    def handle(request):
        qid = request.url.params["ids"]
        calls.append(qid)
        return httpx.Response(200, json={"entities": {qid: {"id": qid, "missing": ""}}})

    install_enrichment_transport(monkeypatch, enrichment_plan(), handle)
    model = CapturingExplanation()
    monkeypatch.setattr(service, "get_explanation_model", lambda: model)
    ids = set()
    for cold in (True, False):
        caplog.clear()
        if not cold:
            model.error = TimeoutError("private details")
        body = request_body()
        if not cold:
            body["origin"] = "Pune"  # Different explanation fingerprint, same warm place cache.
        plan = await client.post("/api/trip/plan", json=body)
        caplog.clear()
        response = await explain(client, plan)
        assert response.status_code == (200 if cold else 503)
        assert (response.json()["ai_explanation"] is not None) == cold
        events = [json.loads(r.getMessage()) for r in caplog.records if r.name == "app.latency"]
        total = events[-1]
        assert total["stage"] == "trip" and total["status"] == response.status_code
        assert total["operation"] == "explanation"
        assert total["request_id"] and total["request_id"] not in ids
        ids.add(total["request_id"])
        assert all(e["request_id"] == total["request_id"] for e in events)
        assert all(0 <= e["inclusive_seconds"] <= total["inclusive_seconds"] for e in events)
        assert total["eligible_stops"] == 3
        assert total["cache_hits"] == (0 if cold else 3)
        assert total["cache_misses"] == total["http_attempts"] == (3 if cold else 0)
        stages = Counter(e["stage"] for e in events)
        for stage in ("trip.context_lookup", "trip.ai.cache_lookup", "trip.ai.reservation", "trip.ai", "trip.ai.model_setup", "trip.ai.client_setup",
                      "trip.ai.client_close", "trip.ai.batch", "trip.ai.batch.cache_init",
                      "trip.ai.graph", "trip.ai.graph.model"):
            assert stages[stage] == 1
        assert stages["trip.ai.batch.cache_read"] == 3
        assert stages["trip.ai.batch.cache_write"] == stages["trip.ai.batch.fetch.http"] == (3 if cold else 0)
        invocation = next(e for e in events if e["stage"] == "trip.ai.graph.model")
        assert invocation["deadline_seconds"] == 40.0
        assert invocation["provider_timeout_seconds"] == 35.0
        assert invocation["outcome"] == ("success" if cold else "provider_timeout")
        if not cold:
            assert invocation["error_type"] == "TimeoutError"
        for sensitive in ("private details", "Trip context JSON", "test-key", "test@example.org"):
            assert sensitive not in json.dumps(events)
    assert len(calls) == 3


def _wrapped_provider_error(cause):
    error = ConnectionError("private details")
    error.__cause__ = cause
    return error


@pytest.mark.asyncio
@pytest.mark.parametrize("error,outcome,status", [
    (None, "deadline_timeout", None),
    (httpx.ReadTimeout("private details"), "provider_timeout", None),
    (httpx.ConnectTimeout("private details"), "provider_timeout", None),
    (TimeoutError("private details"), "provider_timeout", None),
    (httpx.ConnectError("private details"), "provider_error", None),
    (ProviderAPIError(503), "provider_error", 503),
    (ProviderAPIError(529), "provider_error", 529),
    (ProviderAPIError(500), "provider_error", 500),
    (_wrapped_provider_error(ProviderAPIError(504)), "provider_timeout", 504),
    (_wrapped_provider_error(_wrapped_provider_error(ProviderAPIError(504))), "provider_error", None),
    (itinerary_graph.ValidationError.from_exception_data("draft", []), "validation_error", None),
    *((ProviderAPIError(code), "provider_error", None) for code in (None, True, "503", 399, 600)),
])
async def test_model_failure_outcome_preserves_entire_plan(monkeypatch, client, caplog, error, outcome, status):
    monkeypatch.setattr(latency.logger, "handlers", [caplog.handler])
    monkeypatch.setattr(latency.logger, "propagate", False)
    monkeypatch.setattr(main, "run_trip_planning", lambda request: _return(result()))
    baseline = await client.post("/api/trip/plan", json=request_body())
    assert baseline.status_code == 200 and baseline.json()["ai_explanation"] is None
    caplog.clear()
    monkeypatch.setenv("TRAVELFREE_LLM_ENABLED", "true")
    if error is None:
        # Exercise real asyncio cancellation without waiting for the production deadline.
        monkeypatch.setattr(itinerary_graph, "MODEL_DEADLINE_SECONDS", 0.01)

    class Model:
        async def ainvoke(self, prompt):
            if error is not None:
                raise error
            await asyncio.sleep(30)
            pytest.fail("the invocation deadline did not fire")

    monkeypatch.setattr(service, "get_explanation_model", Model)
    response = await asyncio.wait_for(explain(client, baseline), timeout=2)
    assert response.status_code == 503 and response.json()["status"] == "unavailable"
    assert response.json()["ai_explanation"] is None
    if outcome == "validation_error":
        assert response.json()["reason"] == "invalid_model_output"
    events = [json.loads(r.getMessage()) for r in caplog.records if r.name == "app.latency"]
    (invocation,) = [e for e in events if e["stage"] == "trip.ai.graph.model"]
    assert invocation["request_id"] == events[-1]["request_id"]
    assert invocation["outcome"] == outcome
    if status is None:
        assert "provider_http_status" not in invocation
    else:
        assert invocation["provider_http_status"] == status
    assert invocation["deadline_seconds"] == (0.01 if error is None else 40.0)
    assert invocation["provider_timeout_seconds"] == 35.0
    assert "private details" not in caplog.text
    assert "Trip context JSON" not in caplog.text


@pytest.mark.asyncio
async def test_ambiguous_enrichment_is_not_sent_to_model(monkeypatch, client, enrichment_env):
    planned = enrichment_plan()
    model = CapturingExplanation()

    def handler(request):
        qid = request.url.params["ids"]
        return httpx.Response(200, json={"entities": {qid: {
            "id": qid, "type": "item",
            "claims": {"P31": [{"rank": "normal", "mainsnak": {
                "property": "P31", "snaktype": "value", "datatype": "wikibase-item",
                "datavalue": {"type": "wikibase-entityid", "value": {
                    "entity-type": "item", "id": "Q999", "numeric-id": 999,
                }},
            }}]},
        }}})

    install_enrichment_transport(monkeypatch, planned, handler)
    monkeypatch.setattr(service, "get_explanation_model", lambda: model)
    response = await client.post("/api/trip/plan", json=request_body())
    assert response.status_code == 200
    assert (await explain(client, response)).status_code == 200
    assert "place_enrichments" not in json.loads(model.prompts[0].split("Trip context JSON:\n", 1)[1])


@pytest.mark.asyncio
async def test_cache_and_provider_failure_preserve_plan_and_model_fallback(
    monkeypatch, client, enrichment_env, tmp_path,
):
    blocked = tmp_path / "not_a_directory"
    blocked.write_text("file", encoding="utf-8")
    monkeypatch.setenv("TRAVELFREE_ENRICHMENT_CACHE", str(blocked / "cache.sqlite3"))
    clients = install_enrichment_transport(monkeypatch, enrichment_plan(), lambda _: httpx.Response(404))
    model = CapturingExplanation(error=ConnectionError("fake failure"))
    monkeypatch.setattr(service, "get_explanation_model", lambda: model)
    response = await client.post("/api/trip/plan", json=request_body())
    assert response.status_code == 200
    assert response.json()["ai_explanation"] is None
    assert response.json()["route"]["distance_km"] == 541.0
    assert len(response.json()["itinerary"]["stops"]) == 3
    failed = await explain(client, response)
    assert failed.status_code == 503 and failed.json()["reason"] == "provider_error"
    assert len(model.prompts) == 1 and clients[0].is_closed


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [asyncio.CancelledError(), TypeError("unexpected bug")])
async def test_enrichment_cancellation_and_programming_errors_propagate(
    monkeypatch, client, enrichment_env, error,
):
    clients = install_enrichment_transport(
        monkeypatch, enrichment_plan(), lambda _: pytest.fail("Unexpected HTTP"),
    )
    monkeypatch.setattr(service, "get_explanation_model", lambda: CapturingExplanation())

    async def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(service, "enrich_selected_places", fail)
    plan = await client.post("/api/trip/plan", json=request_body())
    with pytest.raises(type(error)):
        await explain(client, plan)
    assert len(clients) == 1 and clients[0].is_closed


@pytest.mark.asyncio
async def test_wikidata_client_initialization_failure_keeps_ai_flow(
    monkeypatch, client, enrichment_env,
):
    planned = enrichment_plan()
    model = CapturingExplanation()
    attempts = []

    def fail_client():
        attempts.append("construct")
        raise OSError("client configuration unavailable")

    monkeypatch.setattr(main, "run_trip_planning", lambda request: _return(planned))
    monkeypatch.setattr(service, "get_explanation_model", lambda: model)
    monkeypatch.setattr(service.httpx, "AsyncClient", fail_client)
    monkeypatch.setattr(service, "enrich_selected_places", lambda *a: pytest.fail("enrichment called"))

    response = await client.post("/api/trip/plan", json=request_body())
    assert response.status_code == 200
    assert response.json()["route"]["distance_km"] == planned.route["distance_km"]
    generated = await explain(client, response)
    assert generated.json()["ai_explanation"] is not None
    assert attempts == ["construct"]
    assert len(model.prompts) == 1
    payload = json.loads(model.prompts[0].split("Trip context JSON:\n", 1)[1])
    assert "place_enrichments" not in payload


@pytest.mark.asyncio
async def test_nonfinite_request_is_a_serializable_validation_error(client):
    body = request_body()
    body["vehicle"]["current_fuel_l"] = float("nan")
    response = await client.post("/api/trip/plan", content=json.dumps(body),
                                 headers={"content-type": "application/json"})
    assert response.status_code == 422
    assert "current_fuel_l" in response.text and "NaN" not in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("remaining,status", [(501, "complete"), (851, "partial")])
async def test_measured_signed_fuel_detour_through_plan_and_snapshot(client, monkeypatch, remaining, status):
    monkeypatch.setattr(trip_planning, "get_route", lambda *_: _return({**ROUTE, "waypoints": None}))
    monkeypatch.setattr(trip_planning, "discover_places", lambda *_: _return([place(1, 0.08)]))
    table = RouteTableResult(
        distances_km=((40, 541), (0, remaining)),
        durations_seconds=((2000, 30000), (0, 27988)), sources=(), destinations=(),
    )
    monkeypatch.setattr(trip_planning, "get_route_table", lambda *_: _return(table))
    response = await client.post("/api/trip/plan", json=request_body())
    assert response.status_code == 200
    payload = response.json()
    assert payload["fuel_plan_status"] == status
    assert payload["validation_status"] == "valid"
    assert payload["itinerary_status"] == "no_candidates"
    assert payload["fuel_analysis"]["recommended_stops"][0]["detour_duration_seconds"] == -12
    _, snapshot = main._resolve_snapshot(payload["explanation_context_id"])
    assert snapshot.fuel_plan_status == status
    assert snapshot.fuel_stops[0].detour_duration_seconds == -12
    assert snapshot.places_discovery_status == "available"
    assert snapshot.combined_route_status == "not_assessed"


@pytest.mark.asyncio
@pytest.mark.parametrize("distance,expected", [
    (10.7999, "not_required"), (10.8, "not_required"), (10.8001, "unavailable"),
])
async def test_fractional_reserve_warning_uses_planner_decision(client, monkeypatch, distance, expected):
    route = {**ROUTE, "distance_km": distance, "waypoints": None}
    monkeypatch.setattr(trip_planning, "get_route", lambda *_: _return(route))
    monkeypatch.setattr(trip_planning, "discover_places", lambda *_: _return([]))
    body = request_body()
    body["vehicle"].update(current_fuel_l=6.6, mileage_kmpl=18, tank_capacity_l=40)
    response = await client.post("/api/trip/plan", json=body)
    assert response.status_code == 200
    data = response.json()
    assert data["fuel_plan_status"] == expected
    assert bool(data["fuel_analysis"]["warnings"]) == (expected != "not_required")


@pytest.mark.asyncio
@pytest.mark.parametrize("mileage", [1e-308, 1e308])
async def test_overflowing_fuel_figures_return_422(client, monkeypatch, mileage):
    monkeypatch.setattr(trip_planning, "get_route", lambda *_: _return(ROUTE))
    monkeypatch.setattr(trip_planning, "discover_places", lambda *_: pytest.fail("Unexpected discovery"))
    body = request_body()
    body["vehicle"]["mileage_kmpl"] = mileage
    response = await client.post("/api/trip/plan", json=body)
    assert response.status_code == 422
    assert "outside the supported range" in response.json()["detail"]


@pytest.mark.asyncio
@pytest.mark.parametrize("remaining,expected,fuel", [(501, "repaired", "complete"), (851, "invalid", "partial")])
async def test_recovery_reaches_api_snapshot_and_graph(client, monkeypatch, remaining, expected, fuel):
    monkeypatch.setattr(trip_planning, "get_route", lambda *_: _return({**ROUTE, "waypoints": None}))
    monkeypatch.setattr(trip_planning, "discover_places", lambda *_: _return([place(1, 0.08)]))
    table = RouteTableResult(distances_km=((40, 541), (0, remaining)),
                             durations_seconds=((2000, 30000), (0, 27988)), sources=(), destinations=())
    monkeypatch.setattr(trip_planning, "get_route_table", lambda *_: _return(table))
    planner = trip_planning.plan_fuel_stops

    def duplicate(**kwargs):
        original = planner(**kwargs)
        return replace(original, recommendations=original.recommendations * 2, warnings=("stale",))

    monkeypatch.setattr(trip_planning, "plan_fuel_stops", duplicate)
    monkeypatch.setenv("TRAVELFREE_LLM_ENABLED", "true")
    model = CapturingExplanation()
    monkeypatch.setattr(service, "get_explanation_model", lambda: model)
    planned = await client.post("/api/trip/plan", json=request_body())
    payload = planned.json()
    assert not model.prompts
    assert len(payload["fuel_analysis"]["recommended_stops"]) == 1
    assert "stale" not in payload["warnings"]
    assert (await explain(client, planned)).status_code == 200
    context = json.loads(model.prompts[0].split("Trip context JSON:\n")[1])
    for data in (payload, context):
        assert data["validation_status"] == expected
        assert data["fuel_plan_status"] == fuel
        assert data["combined_route_status"] == "not_assessed"
    assert context["fuel_stops"] == payload["fuel_analysis"]["recommended_stops"]


@pytest.mark.asyncio
@pytest.mark.parametrize("last_leg,expected", [
    (340, "verified"), (341, "incomplete"), (None, "not_assessed"),
])
async def test_combined_api_and_snapshot_preserve_base_plan(client, monkeypatch, last_leg, expected):
    monkeypatch.setattr(trip_planning, "get_route", lambda *_: _return({**ROUTE, "waypoints": None}))
    pump, cafe = place(1, 0.1), place(2, 0.5, "cafe")
    monkeypatch.setattr(trip_planning, "discover_places", lambda *_: _return([cafe, pump]))

    async def table(coordinates, sources, destinations):
        points = [RouteTableWaypoint(point, 0) for point in coordinates]
        return RouteTableResult(((40, 541), (0, 501)), ((2000, 30000), (0, 28000)),
                                tuple(points[:-1]), tuple(points[1:]))

    monkeypatch.setattr(trip_planning, "get_route_table", table)

    async def ordered(points):
        assert points[1:-1] == [(pump.longitude, pump.latitude), (cafe.longitude, cafe.latitude)]
        if last_leg is None:
            raise RoutingUnavailableError("private provider details")
        return measured_route(points, (50, 510, last_leg), 34500)

    monkeypatch.setattr(trip_planning, "get_ordered_route", ordered)
    response = await client.post("/api/trip/plan", json=request_body(),
                                 headers={"X-TravelFree-Stage-Timings": "1"})
    assert response.status_code == 200
    assert "combined_route_assessment" in json.loads(response.headers["X-TravelFree-Stage-Timings"])
    data = response.json()
    assert data["combined_route_status"] == expected
    assert data["route"]["geometry"] == GEOMETRY
    assert data["route"]["duration_minutes"] == 500
    station = data["fuel_analysis"]["recommended_stops"][0]
    assert station["arrival_basis"] == ("combined_route" if expected == "verified" else "fuel_only")
    assert station["fuel_on_arrival_l"] == (7.5 if expected == "verified" else 8)
    details = data["combined_route"]
    if expected == "not_assessed":
        assert details is None
    else:
        assert details["verified_distance_km"] == (900 if expected == "verified" else None)
        assert details["verified_duration_minutes"] == (575 if expected == "verified" else None)
        if expected == "verified":
            assert details["verified_geometry"]["coordinates"][1:-1] == [
                [pump.longitude, pump.latitude], [cafe.longitude, cafe.latitude],
            ]
        else:
            assert details["verified_geometry"] is None
        assert details["recovery_attempts"] == 0 and not details["removed_stops"]
        assert details["fuel_assumptions"] == {
            "mileage_kmpl": 20, "tank_capacity_l": 50, "initial_fuel_l": 10,
            "reserve_fraction": .15, "reserve_l": 7.5, "optional_refills_included": False,
            "refill_policy": "full_at_required_stops",
        }
        if expected == "incomplete":
            details["verified_distance_km"] = 901
            with pytest.raises(ValueError, match="Only verified routes"):
                main.TripPlanResponse.model_validate(data)
    assert data["route"]["distance_km"] == 541 and data["fuel_plan_status"] == "complete"
    assert data["itinerary"]["stops"][0]["stop_id"] == cafe.stop_id
    assert "private provider details" not in response.text
    assert data["ai_explanation"] is None
    _, snapshot = main._resolve_snapshot(data["explanation_context_id"])
    assert snapshot.combined_route_status == expected
    if expected == "incomplete":
        assert any("below the fuel reserve" in w for w in snapshot.planning_warnings)


@pytest.mark.asyncio
async def test_combined_recovery_publishes_only_verified_visits_to_snapshot(client, monkeypatch):
    pump, a, b = place(1, .1), place(2, .5, "cafe"), place(3, .7, "cafe")
    monkeypatch.setattr(trip_planning, "get_route", lambda *_: _return({**ROUTE, "waypoints": None}))
    monkeypatch.setattr(trip_planning, "discover_places", lambda *_: _return([pump, a, b]))

    async def table(coordinates, sources, destinations):
        if len(sources) == 2:
            return RouteTableResult(((40, 541), (0, 501)), ((2000, 30000), (0, 28000)), (), ())
        points = [RouteTableWaypoint(point, 0) for point in coordinates]
        return RouteTableResult(((300, 400, 541), (0, 100, 245), (None, 0, 145)),
                                ((15000, 20000, 30000), (0, 5000, 15200), (None, 0, 10200)),
                                tuple(points[:-1]), tuple(points[1:]))

    async def ordered(points):
        assert points[1] == (pump.longitude, pump.latitude)
        if len(points) == 5:
            return measured_route(points, (50, 500, 10, 341), 39000)
        assert points[2:-1] == [(b.longitude, b.latitude)]
        return measured_route(points, (45, 500, 349), 36000)

    monkeypatch.setattr(trip_planning, "get_route_table", table)
    monkeypatch.setattr(trip_planning, "get_ordered_route", ordered)
    response = await client.post("/api/trip/plan", json=request_body())
    assert response.status_code == 200
    data = response.json()
    _, snapshot = main._resolve_snapshot(data["explanation_context_id"])
    assert data["combined_route_status"] == snapshot.combined_route_status == "verified"
    assert data["route"]["distance_km"] == 541
    assert data["combined_route"]["verified_distance_km"] == 894
    station = data["fuel_analysis"]["recommended_stops"][0]
    assert station["fuel_on_arrival_l"] == snapshot.fuel_stops[0].fuel_on_arrival_l == 7.75
    assert station["arrival_basis"] == snapshot.fuel_stops[0].arrival_basis == "combined_route"
    assert data["combined_route"]["verified_duration_minutes"] == 600
    assert data["combined_route"]["verified_geometry"]["coordinates"][1:-1] == [
        [pump.longitude, pump.latitude], [b.longitude, b.latitude],
    ]
    assert snapshot.route_duration_minutes == data["route"]["duration_minutes"] == 500
    assert data["combined_route"]["recovery_attempts"] == 1
    assert data["combined_route"]["removed_stops"] == [{"stop_id": a.stop_id, "name": a.name}]
    assert data["validation_status"] == snapshot.validation_status == "repaired"
    assert data["itinerary"] == snapshot.itinerary.model_dump(mode="json")
    assert [s.stop_id for s in snapshot.selected_places] == [b.stop_id]
    assert snapshot.itinerary.stops[0].sequence == 1
    assert len(snapshot.fuel_stops) == 1
    assert any("Required fuel stops are unchanged" in w for w in snapshot.planning_warnings)


@pytest.mark.asyncio
async def test_road_access_replacement_preserves_explorer_and_snapshot(client, monkeypatch):
    visits = [place(i, i / 7, "cafe") for i in range(1, 7)]
    monkeypatch.setattr(trip_planning, "get_route", lambda *_: _return({**ROUTE, "waypoints": None}))
    monkeypatch.setattr(trip_planning, "discover_places", lambda *_: _return(visits))
    calls = []

    async def table(coordinates, sources, destinations):
        calls.append("table")
        points = [RouteTableWaypoint(p, 0) for p in coordinates]
        lon, lat = points[1].location
        points[1] = RouteTableWaypoint((lon, lat + .001945), 215.4)
        size = len(sources)
        distances = tuple((271,) * size for _ in sources)
        durations = tuple((15000,) * size for _ in sources)
        return RouteTableResult(distances, durations, tuple(points[:-1]), tuple(points[1:]))

    async def ordered(points):
        calls.append("ordered")
        assert points[1:-1] == [(p.longitude, p.latitude) for p in visits[1:]]
        return measured_route(points, (95,) * 6)

    monkeypatch.setattr(trip_planning, "get_route_table", table)
    monkeypatch.setattr(trip_planning, "get_ordered_route", ordered)
    body = request_body()
    body["vehicle"]["current_fuel_l"] = 45
    response = await client.post("/api/trip/plan", json=body)
    assert response.status_code == 200 and calls == ["table", "ordered"]
    data = response.json()
    assert data["combined_route_status"] == "verified"
    assert data["combined_route"]["recovery_attempts"] == 0
    assert data["combined_route"]["removed_stops"] == []
    assert any(p["stop_id"] == visits[0].stop_id for p in data["places"])
    assert any("road access" in w for w in data["warnings"])
    _, snapshot = main._resolve_snapshot(data["explanation_context_id"])
    assert [s.stop_id for s in snapshot.selected_places] == [p.stop_id for p in visits[1:]]
    assert [s["sequence"] for s in data["itinerary"]["stops"]] == [1, 2, 3, 4, 5]


@pytest.mark.asyncio
@pytest.mark.parametrize("metres,refill,expected", [
    ((70000.3, 139999.7), False, "verified"),
    ((70000.3, 10000, 129999.7), False, "verified"),
    ((70000, 70000, 70000), False, "verified"),
    ((70000.3, 140000.7), False, "incomplete"),
    ((70000.3, 139999.7), True, "verified"),
    ((70000.3, 10000, 129999.7), True, "verified"),
    ((70000.3, 140000.7), True, "incomplete"),
    ((70000.3, 10000, 130000.7), True, "recovered"),
    ((70000.3, 10000, 130000.7), True, "rejected_recovery"),
])
async def test_osrm_decimal_metres_at_reserve_boundary(client, monkeypatch, metres, refill, expected):
    """Use raw OSRM metres through routing, replay, recovery and API serialization."""
    from app import routing

    # Synthetic north-south corridor with the reserve boundary at 210 km.
    def position(km):
        return routing._GEOD.fwd(72, 19, 180, km * 1000)[:2]

    def candidate(i, km, category):
        lon, lat = position(km)
        return replace(place(i, 0, category), longitude=lon, latitude=lat)

    monkeypatch.setitem(routing.LOCATIONS, "mumbai", position(0))
    monkeypatch.setitem(routing.LOCATIONS, "panaji", position(541 if refill else 210))
    visits = [candidate(i, sum(metres[:i]) / 1000, "cafe") for i in range(1, len(metres))]
    pump = candidate(3, 210, "fuel")
    places = visits + ([pump] if refill else [])
    monkeypatch.setattr(trip_planning, "discover_places", lambda *_: _return(places))
    base_m = 541000 if refill else 200000
    ordered = []

    def osrm(request):
        points = [list(map(float, pair.split(","))) for pair in request.url.path.split("/")[-1].split(";")]
        waypoints = [dict(location=p, distance=0) for p in points]
        if "/table/" in request.url.path:
            # Rows are origin and candidates. Columns are candidates and destination.
            progress = [0] + [210000 if p == [pump.longitude, pump.latitude] else 70000 * i
                              for i, p in enumerate(points[1:-1], 1)] + [base_m]
            return httpx.Response(200, json=dict(
                code="Ok", sources=waypoints[:-1], destinations=waypoints[1:],
                distances=[[abs(b - a) for b in progress[1:]] for a in progress[:-1]],
                durations=[[15000] * (len(points) - 1) for _ in points[:-1]],
            ))
        if len(points) == 2:
            route = dict(geometry=dict(type="LineString", coordinates=points), distance=base_m, duration=30000)
        else:
            ordered.append(points)
            before = metres
            if len(ordered) > 1:
                first = metres[0] if points[1] == ordered[0][1] else sum(metres[:2])
                before = (first, round(210000 - first, 1))
            distances = before + ((331000,) if refill else ())
            assert len(points) == len(distances) + 1
            if refill:
                assert points[-2] == [pump.longitude, pump.latitude]
            route = dict(distance=sum(distances), duration=1000 * len(distances),
                         geometry=dict(type="LineString", coordinates=points),
                         legs=[dict(distance=m, duration=1000) for m in distances])
            if expected == "rejected_recovery" and len(ordered) > 1:
                route["geometry"]["coordinates"] = [points[0], [0, 0], *points[1:]]
        return httpx.Response(200, json=dict(code="Ok", routes=[route], waypoints=waypoints))

    transport = httpx.MockTransport(osrm)
    factory = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: factory(transport=transport, **kw))
    body = request_body()
    # 20 L minus 6 L reserve at 15 km/L gives exactly 210 km.
    body["vehicle"].update(mileage_kmpl=15, tank_capacity_l=40, current_fuel_l=20)
    response = await client.post("/api/trip/plan", json=body)
    assert response.status_code == 200
    data = response.json()
    details = data["combined_route"]
    if expected == "rejected_recovery":
        assert len(ordered) == 2 and data["combined_route_status"] == "incomplete"
        assert details["verified_geometry"] is details["verified_duration_minutes"] is None
        assert details["verified_distance_km"] is None and not details["removed_stops"]
        assert [s["stop_id"] for s in data["itinerary"]["stops"]] == [v.stop_id for v in visits]
        assert data["route"]["geometry"]["coordinates"] == [ordered[0][0], ordered[0][-1]]
        return
    recovered = expected == "recovered"
    assert len(ordered) == (2 if recovered else 1)
    assert details["recovery_attempts"] == len(details["removed_stops"]) == int(recovered)
    assert len(data["itinerary"]["stops"]) == len(visits) - int(recovered)
    assert data["validation_status"] == ("repaired" if recovered else "valid")
    assert data["combined_route_status"] == ("verified" if recovered else expected)
    if expected == "incomplete":
        assert details["verified_distance_km"] is None
        assert details["verified_duration_minutes"] is None and details["verified_geometry"] is None
    else:
        assert details["verified_distance_km"] == (541 if refill else 210)
        assert details["verified_geometry"]["coordinates"] == ordered[-1]
        assert details["verified_duration_minutes"] == (len(ordered[-1]) - 1) * 1000 / 60
