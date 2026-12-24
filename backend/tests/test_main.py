import httpx
import pytest
import pytest_asyncio

from app import main, places as places_service, trip_planning
from app.fuel import FuelResult, FuelStopRecommendation, SequentialFuelPlan
from app.places import (
    OSMPlace,
    OverpassMalformedResponseError,
    OverpassUnavailableError,
)
from app.routing import (
    RoutingMalformedResponseError,
    RoutingUnavailableError,
    UnsupportedLocationError,
)
from app.trip_planning import TripPlanningResult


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


@pytest.mark.asyncio
async def test_complete_response_maps_required_optional_stops_and_signed_detour(monkeypatch, client):
    first = place(1, 0.3)
    second = place(2, 0.7)
    planned = result(
        places=[first, second],
        recommendations=[
            recommendation(first, "required", -0.61),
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
    assert stops[0]["detour_duration_seconds"] == 90.0
    assert stops[0]["fuel_on_arrival_l"] == 8.5
    assert stops[0]["refill_assumption"] == "MVP assumption: refill to tank capacity."
    assert stops[0]["reason"] == "required stop test reason."
    assert [place["stop_id"] for place in payload["places"]] == ["node/1", "node/2"]
    assert "planner warning" in payload["warnings"]
    assert "candidate warning" in payload["warnings"]
    assert payload["itinerary"] == {"summary": "", "stops": []}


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
    assert response.json()["detail"] == str(error)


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
