from dataclasses import replace

import pytest

from app.combined_route import assess_combined_route, ordered_stops, recovery_candidate
from app.fuel import FuelStationCandidate, plan_fuel_stops
from app.places import OSMPlace
from app.routing import OrderedRoute
from app.schemas import CombinedRouteGeometry, ItineraryResult, TripPlanRequest


@pytest.fixture
def journey():
    request = TripPlanRequest(origin="Mumbai", destination="Panaji", vehicle={
        "mileage_kmpl": 10, "current_fuel_l": 20, "tank_capacity_l": 40,
    })
    station = OSMPlace("node/2", "node", 2, "Station", "fuel", 17, 73, {"fuel:petrol": "yes"})
    fuel = plan_fuel_stops(
        current_fuel_l=20, tank_capacity_l=40, mileage_kmpl=10, reserve_fraction=0.15,
        destination_route_distance_km=450,
        station_candidates=[FuelStationCandidate(station, 120, 120, 330, 0, 0, True)],
    )
    itinerary = ItineraryResult(stops=[
        dict(stop_id=f"node/{key}", category="cafe", sequence=index, latitude=17,
             longitude=72 + key / 2, route_progress_km=progress)
        for index, (key, progress) in enumerate([(1, 80), (3, 260)], 1)
    ])
    assert fuel.status == "complete"
    legs = {("origin", "node/1"): 80, ("node/1", "node/2"): 60,
            ("node/2", "node/3"): 150, ("node/3", "destination"): 190}
    return request, itinerary, fuel, legs


def test_exact_reserve_before_full_refill_and_at_destination(journey):
    request, itinerary, fuel, legs = journey
    assert ordered_stops(itinerary, fuel) == ("origin", "node/1", "node/2", "node/3", "destination")
    result = assess_combined_route(request, itinerary, fuel, "repaired", legs)
    assert result.status == "verified"
    assert result.station_arrivals_l == {"node/2": 6}
    assert fuel.recommendations[0].fuel_on_arrival_l == 8


def test_exact_empty_arrival_does_not_publish_negative_roundoff(journey):
    request, itinerary, fuel, legs = journey
    request.preferences.reserve_fraction = 0
    request.vehicle.current_fuel_l = 0.7
    request.vehicle.mileage_kmpl = 3
    # Binary subtraction 0.7 - 2.1 / 3 would give a tiny negative result.
    measured = dict(zip(legs, [1, 1.1, 20, 30], strict=True))
    result = assess_combined_route(request, itinerary, fuel, "valid", measured)
    assert result.status == "verified" and result.station_arrivals_l == {"node/2": 0}


@pytest.mark.parametrize("leg", [("node/1", "node/2"), ("node/3", "destination")])
def test_sightseeing_can_break_a_complete_fuel_plan(journey, leg):
    request, itinerary, fuel, legs = journey
    legs[leg] += 0.1
    result = assess_combined_route(request, itinerary, fuel, "valid", legs)
    assert result.status == "incomplete" and result.failed_leg == leg


@pytest.mark.parametrize("value", [None, -1, float("nan"), float("inf"), True, "60"])
def test_missing_or_invalid_driving_leg_never_uses_reverse_distance(journey, value):
    request, itinerary, fuel, legs = journey
    legs["node/1", "node/2"] = value
    legs["node/2", "node/1"] = 60
    result = assess_combined_route(request, itinerary, fuel, "valid", legs)
    assert result.status == "not_assessed" and result.reason == "missing_measurement"


def test_optional_refill_requires_explicit_inclusion(journey):
    request, itinerary, fuel, legs = journey
    optional = replace(fuel, status="not_required",
                       recommendations=(replace(fuel.recommendations[0], stop_kind="optional"),))
    legs["node/1", "node/3"] = 180
    assert assess_combined_route(request, itinerary, optional, "valid", legs).status == "incomplete"
    result = assess_combined_route(request, itinerary, optional, "valid", legs, include_optional=True)
    assert result.status == "verified"


@pytest.mark.parametrize("validation,status", [
    ("invalid", "complete"), ("valid", "partial"), ("valid", "unavailable"), ("valid", "unsupported"),
])
def test_ineligible_plans_are_never_verified(journey, validation, status):
    request, itinerary, fuel, legs = journey
    result = assess_combined_route(request, itinerary, replace(fuel, status=status), validation, legs)
    assert result.status == "not_assessed"


@pytest.mark.asyncio
async def test_ordered_request_skips_optional_stop_but_includes_sightseeing(journey, monkeypatch):
    from app import trip_planning
    request, itinerary, fuel, _ = journey
    optional = replace(fuel, status="not_required",
                       recommendations=(replace(fuel.recommendations[0], stop_kind="optional"),))
    calls = []

    async def measure(points):
        calls.append(points)
        return OrderedRoute((40, 60, 40), 8400, CombinedRouteGeometry(type="LineString", coordinates=points))

    monkeypatch.setattr(trip_planning, "get_ordered_route", measure)
    result = await trip_planning._measure_combined_route(
        request, itinerary, optional, "repaired", (72, 18), (74, 16), {"combined_route": 0},
    )
    assert calls == [[(72, 18), (72.5, 17), (73.5, 17), (74, 16)]]
    assert result.status == "verified"
    assert not result.station_arrivals_l


@pytest.mark.asyncio
@pytest.mark.parametrize("validation,status", [("valid", "partial"), ("invalid", "complete")])
async def test_skip_partial_or_invalid_before_network(journey, monkeypatch, validation, status):
    from app import trip_planning
    request, itinerary, fuel, _ = journey
    monkeypatch.setattr(trip_planning, "get_ordered_route",
                        lambda *_: pytest.fail("No network request permitted"))
    result = await trip_planning._measure_combined_route(
        request, itinerary, replace(fuel, status=status), validation, (72, 18), (74, 16), {},
    )
    assert result.status == "not_assessed"


def test_recovery_targets_only_failed_tank_and_keeps_two_refills(journey):
    _, itinerary, fuel, _ = journey
    first = fuel.recommendations[0]
    second = replace(first, station=replace(first.station, stop_id="node/4", osm_id=4),
                     route_progress_km=320)
    fuel = replace(fuel, recommendations=(first, second))
    itinerary.stops[0].detour_distance_km = 30
    itinerary.stops[1].detour_distance_km = 2
    candidate = recovery_candidate(itinerary, fuel, ("node/3", "node/4"))
    assert ordered_stops(candidate, fuel) == ("origin", "node/1", "node/2", "node/4", "destination")
    assert recovery_candidate(itinerary, fuel, ("node/4", "destination")) is None
    assert recovery_candidate(candidate, fuel, ("origin", "node/1")) is None


@pytest.mark.parametrize("distance,removed", [(10, "node/3"), (5, "node/1")])
def test_recovery_prioritises_distance_then_id_and_never_drops_later_visit(journey, distance, removed):
    _, itinerary, fuel, _ = journey
    fuel = replace(fuel, recommendations=(), status="not_required")
    itinerary.stops[0].detour_distance_km = 5
    itinerary.stops[1].detour_distance_km = distance
    itinerary.stops.append(itinerary.stops[1].model_copy(update={
        "sequence": 3, "stop_id": "node/5", "detour_distance_km": 50, "route_progress_km": 300,
    }))
    before = itinerary.model_copy(deep=True)
    candidate = recovery_candidate(itinerary, fuel, ("node/1", "node/3"))
    assert [s.stop_id for s in candidate.stops] == [s.stop_id for s in before.stops if s.stop_id != removed]
    assert [s.sequence for s in candidate.stops] == [1, 2]
    assert itinerary == before


def test_combined_details_reflect_actual_reserve_and_only_measured_legs(journey):
    request, itinerary, fuel, legs = journey
    request.preferences.reserve_fraction = 0.1
    result = assess_combined_route(request, itinerary, fuel, "valid", legs)
    assert result.details.verified_distance_km == 480
    assert result.details.fuel_assumptions.reserve_l == 4
    assert result.details.fuel_assumptions.reserve_fraction == 0.1
    legs.pop(("node/3", "destination"))
    assert assess_combined_route(request, itinerary, fuel, "valid", legs).details is None


@pytest.mark.parametrize("mileage,legs", [
    (15, (8, 70, 132)), (15, (8, 8, 194)), (15, (35, 35, 140)),
    (14.7, (8.1, 70.2, 127.5)), (14.7, (0, 0, 205.8)),
])
def test_reserve_does_not_depend_on_leg_subdivision(journey, mileage, legs):
    request, itinerary, fuel, _ = journey
    request.vehicle.mileage_kmpl = mileage
    fuel = replace(fuel, recommendations=(), status="not_required")
    distances = dict(zip([("origin", "node/1"), ("node/1", "node/3"), ("node/3", "destination")], legs))
    assert assess_combined_route(request, itinerary, fuel, "valid", distances).status == "verified"
    distances["node/3", "destination"] += .001
    assert assess_combined_route(request, itinerary, fuel, "valid", distances).status == "incomplete"


def test_multiple_required_refills_and_equal_progress_preserve_reserve(journey):
    request, itinerary, fuel, _ = journey
    request.vehicle.mileage_kmpl = 15
    first = fuel.recommendations[0]
    second = replace(first, station=replace(first.station, stop_id="node/4", osm_id=4),
                     route_progress_km=260)
    fuel = replace(fuel, recommendations=(first, second))
    itinerary.stops[0].route_progress_km = first.route_progress_km
    order = ordered_stops(itinerary, fuel)
    assert order == ("origin", "node/1", "node/2", "node/3", "node/4", "destination")
    legs = dict(zip(zip(order, order[1:]), [8, 202, 100, 410, 510]))
    result = assess_combined_route(request, itinerary, fuel, "valid", legs)
    assert result.status == "verified" and result.details.verified_distance_km == 1230
    assert result.station_arrivals_l == {"node/2": 6, "node/4": 6}
    shorter = {**legs, ("node/3", "node/4"): 380}
    assert assess_combined_route(request, itinerary, fuel, "valid", shorter).station_arrivals_l == {
        "node/2": 6, "node/4": 8,
    }
    for leg in [("node/1", "node/2"), ("node/3", "node/4"), ("node/4", "destination")]:
        result = assess_combined_route(request, itinerary, fuel, "valid", {**legs, leg: legs[leg] + .001})
        assert result.status == "incomplete" and result.failed_leg == leg
        assert not result.station_arrivals_l
