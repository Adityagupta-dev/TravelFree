from dataclasses import replace

import pytest

from app.fuel import FuelStationCandidate
from app.itinerary import ItineraryCandidate, build_measured_itinerary
from app.plan_validation import PlanningEvidence, checked_visits, replay_fuel, validate_plan
from app.places import OSMPlace
from app.schemas import TripPlanRequest


@pytest.fixture
def evidence():
    request = TripPlanRequest(origin="Mumbai", destination="Panaji", vehicle=dict(
        mileage_kmpl=10, tank_capacity_l=40, current_fuel_l=20))
    a, b, x, y = [OSMPlace(stop_id=f"node/{i}", osm_type="node", osm_id=i, name="Same",
                         category="fuel" if i < 3 else "cafe", latitude=17, longitude=73,
                         tags={"fuel:petrol": "yes"}) for i in range(1, 5)]
    return PlanningEvidence(request, {"distance_km": 600}, {p.stop_id: p for p in (a,b,x,y)},
        {p.stop_id for p in (a,b,x,y)}, {
            a.stop_id: FuelStationCandidate(a, 100, 100, 500, 0, -1, True),
            b.stop_id: FuelStationCandidate(b, 400, 400, 200, 0, 0, True)},
        {(a.stop_id,b.stop_id): 300},
        {p.stop_id: ItineraryCandidate(p, i, 1, 60) for i,p in enumerate((x,y))})


def visits(e):
    return build_measured_itinerary(list(e.visits.values()), 15)[0]


def test_sequential_and_same_names(evidence):
    plan = evidence.replan()
    assert len(plan.recommendations) == 2
    assert replay_fuel(evidence, plan).status == "complete"
    assert len(checked_visits(evidence, visits(evidence)).stops) == 2


@pytest.mark.parametrize("legs", [{}, {("node/2","node/1"): 1}, {("node/1","node/2"): 341}])
def test_unverified_leg_only_keeps_prefix(evidence, legs):
    result = replay_fuel(replace(evidence, legs=legs), evidence.replan())
    assert result.status == "partial"
    assert [s.station.stop_id for s in result.recommendations] == ["node/1"]


def test_altered_first_station_never_splices_second(evidence):
    plan = evidence.replan()
    a, b = plan.recommendations
    altered = replace(a, station=replace(a.station, latitude=16))
    assert not replay_fuel(evidence, replace(plan, recommendations=(altered,b))).recommendations


@pytest.mark.parametrize("change", [dict(stop_id="way/1"), dict(latitude=90),
    dict(metadata={"historic":"invented"}), dict(detour_duration_seconds=None)])
def test_reject_changed_visit(evidence, change):
    proposal = visits(evidence)
    proposal.stops[0] = proposal.stops[0].model_copy(update=change)
    assert [s.stop_id for s in checked_visits(evidence, proposal).stops] == ["node/4"]

def test_repair_replays_chain_and_restores_order(evidence):
    fuel = evidence.replan()
    proposal = visits(evidence)
    a,b = proposal.stops
    proposal.stops = [b,a,b]
    bad = replace(fuel, recommendations=fuel.recommendations[1:])
    result, itinerary, status, warnings = validate_plan(evidence, bad, proposal)
    assert status == "repaired" and warnings
    assert result == fuel
    assert itinerary.stops == [a,b]


def test_unrecoverable_fuel_keeps_valid_visits(evidence):
    fuel = evidence.replan()
    result, itinerary, status, warnings = validate_plan(replace(evidence, legs={}), fuel, visits(evidence))
    assert status == "invalid" and warnings
    assert result.status == "partial" and len(result.recommendations) == 1
    assert len(itinerary.stops) == 2


def test_failed_second_check_preserves_fuel_prefix(evidence, monkeypatch):
    original = evidence.replan()
    monkeypatch.setattr(PlanningEvidence, "replan", lambda self: original)
    result, _, status, _ = validate_plan(replace(evidence, legs={}), original, visits(evidence))
    assert status == "invalid"
    assert result.recommendations == original.recommendations[:1]


def test_invalid_visits_keep_fuel(evidence):
    original = evidence.replan()
    fuel, itinerary, status, _ = validate_plan(replace(evidence, visits={}), original, visits(evidence))
    assert fuel == original and not itinerary.stops
    assert status == "repaired"


def test_optional_refill_rechecked_without_trusting_selector(evidence, monkeypatch):
    a, b = evidence.fuel.values()
    a = replace(a, origin_to_station_driving_distance_km=40, station_to_destination_driving_distance_km=90)
    b = replace(b, origin_to_station_driving_distance_km=120, station_to_destination_driving_distance_km=10)
    direct = replace(evidence, route={"distance_km": 130}, fuel={"node/1": a, "node/2": b})
    plan = direct.replan()
    assert plan.recommendations[0].stop_kind == "optional"
    monkeypatch.setattr(PlanningEvidence, "replan", lambda self: plan)
    assert replay_fuel(direct, plan) == plan
    for altered in [
        replace(direct, fuel={"node/1": a}),
        replace(direct, route={"distance_km": 90}),
        replace(direct, fuel={"node/1": replace(a, station_to_destination_driving_distance_km=291),
                              "node/2": b}),
        replace(direct, fuel={"node/1": replace(a, station_to_destination_driving_distance_km=341),
                              "node/2": b}),
    ]:
        result, _, status, _ = validate_plan(altered, plan, visits(direct))
        assert status == "invalid" and not result.recommendations


@pytest.mark.parametrize("change", [
    {"refill_assumption": "partial"}, {"fuel_on_arrival_l": 20}, {"detour_duration_seconds": 5},
    {"route_progress_km": 99}, {"stop_kind": "optional"},
])
def test_reject_tampered_station_measurement_or_assumption(evidence, change):
    plan = evidence.replan()
    a, b = plan.recommendations
    bad = replace(plan, recommendations=(replace(a, **change), b))
    assert not replay_fuel(evidence, bad).recommendations
    assert validate_plan(evidence, bad, visits(evidence))[0] == plan


def test_compatibility_and_corridor_are_rechecked(evidence):
    plan = evidence.replan()
    evidence.originals["node/1"].tags["fuel:petrol"] = "no"
    assert not replay_fuel(evidence, plan).recommendations
    evidence.corridor_ids.remove("node/3")
    assert [s.stop_id for s in checked_visits(evidence, visits(evidence)).stops] == ["node/4"]


def test_complete_replay_survives_redundant_suffix_and_greedy_dead_end(evidence):
    plan = evidence.replan()
    a, b = plan.recommendations
    c = replace(a.station, stop_id="node/5", osm_id=5)
    alternative = replace(evidence.fuel["node/1"], station=c, route_progress_km=130,
                          origin_to_station_driving_distance_km=130, detour_distance_km=-1)
    e = replace(evidence, originals={**evidence.originals, c.stop_id: c},
                corridor_ids=evidence.corridor_ids | {c.stop_id},
                fuel={**evidence.fuel, c.stop_id: alternative})
    assert e.replan().status == "partial"
    bad = replace(plan, recommendations=(a, b, b), warnings=("Discarded station",))
    actual, _, status, _ = validate_plan(e, bad, visits(e))
    assert actual == plan and status == "repaired"

    # Neither branch now completes. The alternative does not extend the original prefix.
    broken = replace(e, legs={})
    actual, _, status, _ = validate_plan(broken, bad, visits(e))
    assert actual.recommendations == (a,) and status == "invalid"
    assert "Discarded station" not in actual.warnings


def test_missing_uncertainty_and_false_completion_are_rebuilt(evidence):
    a = evidence.fuel["node/1"].station
    a.tags.clear()
    partial = replace(evidence, legs={})
    plan = partial.replan()
    stop = replace(plan.recommendations[0], reason="A full tank reaches the destination.")
    bad = replace(plan, recommendations=(stop,), warnings=("Stale warning",))
    result, _, status, _ = validate_plan(partial, bad, visits(partial))
    assert status == "repaired" and result.status == "partial"
    assert result == plan
    assert "unconfirmed" in result.recommendations[0].reason
    assert "another measured" in result.recommendations[0].reason
    assert any("unconfirmed" in w for w in result.warnings)


@pytest.mark.parametrize("distance,detour,allowed", [
    (289.9, 10, True), (290, 10, True), (290.1, 10, False), (290, 10.01, False),
])
def test_optional_policy_boundaries_and_reason(evidence, distance, detour, allowed):
    a, b = evidence.fuel.values()
    a = replace(a, origin_to_station_driving_distance_km=40, detour_distance_km=detour,
                station_to_destination_driving_distance_km=distance)
    b = replace(b, origin_to_station_driving_distance_km=120)
    e = replace(evidence, route={"distance_km": 130}, fuel={"node/1": a, "node/2": b})
    relaxed = replace(e, optional_margin_km=40, optional_detour_km=11)
    proposal = relaxed.replan()
    assert replay_fuel(relaxed, proposal) == proposal
    bad = replace(proposal, recommendations=(replace(proposal.recommendations[0], reason="stale"),))
    result = replay_fuel(e, bad)
    assert bool(result.recommendations) is allowed
    assert result == e.replan()
    if allowed:
        assert "node/2" in result.recommendations[0].reason
        assert "50 km" in result.recommendations[0].reason


@pytest.mark.parametrize("field,value", [
    ("sequence", True), ("sequence", "1"), ("route_progress_km", False),
    ("detour_distance_km", True), ("detour_duration_seconds", float("nan")),
    ("latitude", float("inf")), ("longitude", "73"),
])
def test_unchecked_visit_values_cannot_pass_by_equality(evidence, field, value):
    bad = visits(evidence)
    bad.stops[0] = bad.stops[0].model_copy(update={field: value})
    _, checked, status, _ = validate_plan(evidence, evidence.replan(), bad)
    assert status == "repaired"
    assert [stop.stop_id for stop in checked.stops] == ["node/4"]


@pytest.mark.parametrize("change", [
    {"detour_distance_km": False}, {"fuel_on_arrival_l": float("nan")},
    {"detour_duration_seconds": -float("inf")}, {"route_progress_km": "100"},
])
def test_strict_proposed_fuel_measurements(evidence, change):
    plan = evidence.replan()
    bad = replace(plan, recommendations=(replace(plan.recommendations[0], **change),))
    assert not replay_fuel(evidence, bad).recommendations


def test_equal_progress_uses_stable_id_order(evidence):
    a, b = evidence.fuel.values()
    e = replace(evidence, fuel={"node/2": replace(b, route_progress_km=100), "node/1": a})
    plan = e.replan()
    assert replay_fuel(e, plan).status == "complete"
    assert [s.station.stop_id for s in plan.recommendations] == ["node/1", "node/2"]


def test_station_category_is_identity_evidence(evidence):
    plan = evidence.replan()
    stop = plan.recommendations[0]
    bad = replace(stop, station=replace(stop.station, category="cafe"))
    assert not replay_fuel(evidence, replace(plan, recommendations=(bad,))).recommendations
