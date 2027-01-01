import pytest

from app.fuel import (
    FuelStationCandidate,
    calculate_fuel,
    classify_fuel_compatibility,
    evaluate_fuel_station,
    plan_fuel_stops,
    simulate_full_refill,
)
from app.places import OSMPlace
from app.schemas import TripPlanRequest


def test_reserve_is_based_on_tank_capacity_and_separate_outputs():
    result = calculate_fuel(
        distance_km=300, mileage_kmpl=15, tank_capacity_l=45,
        current_fuel_l=20,
    )
    assert result.safe_range_km == pytest.approx(198.75)
    assert result.estimated_fuel_required_l == pytest.approx(20)
    assert result.additional_fuel_required_l == pytest.approx(6.75)


def test_zero_range_when_current_fuel_is_at_or_below_reserve():
    result = calculate_fuel(
        distance_km=0, mileage_kmpl=10, tank_capacity_l=40,
        current_fuel_l=5, reserve_fraction=0.15,
    )
    assert result.safe_range_km == 0
    assert result.additional_fuel_required_l == pytest.approx(1)


def test_trip_within_range_has_no_additional_fuel_requirement():
    result = calculate_fuel(
        distance_km=100, mileage_kmpl=15, tank_capacity_l=45,
        current_fuel_l=20,
    )
    assert result.additional_fuel_required_l == 0


@pytest.mark.parametrize("kwargs", [
    {"distance_km": -1, "mileage_kmpl": 10, "tank_capacity_l": 40, "current_fuel_l": 10},
    {"distance_km": 1, "mileage_kmpl": 0, "tank_capacity_l": 40, "current_fuel_l": 10},
    {"distance_km": 1, "mileage_kmpl": 10, "tank_capacity_l": 0, "current_fuel_l": 0},
    {"distance_km": 1, "mileage_kmpl": 10, "tank_capacity_l": 40, "current_fuel_l": 41},
    {"distance_km": 1, "mileage_kmpl": 10, "tank_capacity_l": 40, "current_fuel_l": 10, "reserve_fraction": 1},
])
def test_fuel_engine_rejects_invalid_inputs(kwargs):
    with pytest.raises(ValueError):
        calculate_fuel(**kwargs)


def test_request_schema_rejects_fuel_outside_tank():
    with pytest.raises(ValueError):
        TripPlanRequest.model_validate({
            "origin": "Mumbai", "destination": "Panaji",
            "vehicle": {"mileage_kmpl": 10, "tank_capacity_l": 30, "current_fuel_l": 31},
        })


def test_evaluate_fuel_station_calculates_arrival_fuel_and_reachability():
    result = evaluate_fuel_station(
        current_fuel_l=20,
        tank_capacity_l=40,
        mileage_kmpl=10,
        reserve_fraction=0.15,
        distance_to_station_km=100,
    )

    assert result.reserve_fuel_l == pytest.approx(6)
    assert result.fuel_used_l == pytest.approx(10)
    assert result.fuel_on_arrival_l == pytest.approx(10)
    assert result.reachable is True
    assert "Reachable" in result.reason


def test_evaluate_fuel_station_allows_exact_reserve_boundary():
    result = evaluate_fuel_station(
        current_fuel_l=10,
        tank_capacity_l=40,
        mileage_kmpl=10,
        reserve_fraction=0.15,
        distance_to_station_km=40,
    )

    assert result.fuel_on_arrival_l == pytest.approx(result.reserve_fuel_l)
    assert result.reachable is True


def test_evaluate_fuel_station_marks_insufficient_fuel_unreachable():
    result = evaluate_fuel_station(
        current_fuel_l=10,
        tank_capacity_l=40,
        mileage_kmpl=10,
        reserve_fraction=0.15,
        distance_to_station_km=41,
    )

    assert result.fuel_on_arrival_l == pytest.approx(5.9)
    assert result.reachable is False
    assert "Not reachable" in result.reason


def test_simulate_full_refill_uses_tank_capacity_as_starting_fuel():
    result = simulate_full_refill(
        tank_capacity_l=40,
        mileage_kmpl=10,
        reserve_fraction=0.15,
        next_leg_distance_km=100,
    )

    assert result.starting_fuel_l == 40
    assert result.reserve_fuel_l == pytest.approx(6)
    assert result.fuel_used_l == pytest.approx(10)
    assert result.fuel_on_arrival_l == pytest.approx(30)
    assert result.reachable is True
    assert "refill to tank capacity" in result.reason


def test_simulate_full_refill_allows_exact_reserve_boundary():
    result = simulate_full_refill(
        tank_capacity_l=40,
        mileage_kmpl=10,
        reserve_fraction=0.15,
        next_leg_distance_km=340,
    )

    assert result.fuel_on_arrival_l == pytest.approx(result.reserve_fuel_l)
    assert result.reachable is True


def test_simulate_full_refill_marks_long_next_leg_unreachable():
    result = simulate_full_refill(
        tank_capacity_l=40,
        mileage_kmpl=10,
        reserve_fraction=0.15,
        next_leg_distance_km=341,
    )

    assert result.reachable is False
    assert result.fuel_on_arrival_l == pytest.approx(5.9)
    assert "not reachable" in result.reason


@pytest.mark.parametrize(
    "kwargs",
    [
        {"current_fuel_l": True},
        {"current_fuel_l": "20"},
        {"current_fuel_l": -1},
        {"current_fuel_l": 41},
        {"current_fuel_l": float("nan")},
        {"current_fuel_l": float("inf")},
        {"tank_capacity_l": True},
        {"tank_capacity_l": "40"},
        {"tank_capacity_l": 0},
        {"tank_capacity_l": float("nan")},
        {"tank_capacity_l": float("inf")},
        {"mileage_kmpl": False},
        {"mileage_kmpl": "10"},
        {"mileage_kmpl": 0},
        {"mileage_kmpl": float("nan")},
        {"mileage_kmpl": float("inf")},
        {"reserve_fraction": True},
        {"reserve_fraction": "0.15"},
        {"reserve_fraction": -0.1},
        {"reserve_fraction": 1},
        {"reserve_fraction": float("nan")},
        {"reserve_fraction": float("inf")},
        {"distance_to_station_km": True},
        {"distance_to_station_km": "10"},
        {"distance_to_station_km": -1},
        {"distance_to_station_km": float("nan")},
        {"distance_to_station_km": float("inf")},
    ],
)
def test_evaluate_fuel_station_rejects_invalid_inputs(kwargs):
    values = {
        "current_fuel_l": 20,
        "tank_capacity_l": 40,
        "mileage_kmpl": 10,
        "reserve_fraction": 0.15,
        "distance_to_station_km": 50,
    }
    values.update(kwargs)

    with pytest.raises(ValueError):
        evaluate_fuel_station(**values)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"tank_capacity_l": True},
        {"tank_capacity_l": "40"},
        {"tank_capacity_l": 0},
        {"tank_capacity_l": float("nan")},
        {"tank_capacity_l": float("inf")},
        {"mileage_kmpl": False},
        {"mileage_kmpl": "10"},
        {"mileage_kmpl": 0},
        {"mileage_kmpl": float("nan")},
        {"mileage_kmpl": float("inf")},
        {"reserve_fraction": True},
        {"reserve_fraction": "0.15"},
        {"reserve_fraction": -0.1},
        {"reserve_fraction": 1},
        {"reserve_fraction": float("nan")},
        {"reserve_fraction": float("inf")},
        {"next_leg_distance_km": True},
        {"next_leg_distance_km": "10"},
        {"next_leg_distance_km": -1},
        {"next_leg_distance_km": float("nan")},
        {"next_leg_distance_km": float("inf")},
    ],
)
def test_simulate_full_refill_rejects_invalid_inputs(kwargs):
    values = {
        "tank_capacity_l": 40,
        "mileage_kmpl": 10,
        "reserve_fraction": 0.15,
        "next_leg_distance_km": 50,
    }
    values.update(kwargs)

    with pytest.raises(ValueError):
        simulate_full_refill(**values)


def make_station(stop_id: str, longitude: float = 73.0) -> OSMPlace:
    osm_type, osm_id = stop_id.split("/")
    return OSMPlace(
        stop_id=stop_id,
        osm_type=osm_type,
        osm_id=int(osm_id),
        name=f"Fuel {osm_id}",
        category="fuel",
        latitude=19.0,
        longitude=longitude,
        tags={"amenity": "fuel", "name": f"Fuel {osm_id}", "fuel:petrol": "yes"},
    )


def make_candidate(
    stop_id: str,
    *,
    progress: float,
    origin_distance: float,
    destination_distance: float,
    detour_distance: float = 1.0,
    detour_seconds: float = 60.0,
    eligible: bool = True,
) -> FuelStationCandidate:
    return FuelStationCandidate(
        station=make_station(stop_id),
        route_progress_km=progress,
        origin_to_station_driving_distance_km=origin_distance,
        station_to_destination_driving_distance_km=destination_distance,
        detour_distance_km=detour_distance,
        detour_duration_seconds=detour_seconds,
        corridor_eligible=eligible,
    )


@pytest.mark.parametrize("fuel,tags,expected", [
    ("petrol", {"fuel:petrol": "yes"}, "compatible"),
    (" Diesel ", {" FUEL:Diesel ": " YES "}, "compatible"),
    ("diesel", {"fuel:diesel": "No"}, "incompatible"),
    ("petrol", {"fuel:petrol": "yes", "Fuel:Petrol": " NO "}, "incompatible"),
    ("petrol", {"fuel:diesel": "yes", "fuel:octane_91": "no"}, "unknown"),
    ("diesel", {}, "unknown"),
    ("diesel", {"fuel:diesel": None}, "unknown"),
    ("diesel", {"fuel:diesel": "maybe"}, "unknown"),
    ("diesel", {"fuel:diesel": "yes", "FUEL:DIESEL": ""}, "unknown"),
])
def test_fuel_compatibility(fuel, tags, expected):
    original = tags.copy()
    assert classify_fuel_compatibility(tags, fuel) == expected
    assert tags == original


def test_required_fuel_preference_and_unknown_fallback():
    unknown = make_candidate("node/1", progress=10, origin_distance=10, destination_distance=90)
    compatible = make_candidate("node/2", progress=20, origin_distance=20,
                                destination_distance=85, detour_distance=5)
    compatible.station.tags["fuel:diesel"] = "yes"
    incompatible = make_candidate("node/3", progress=5, origin_distance=5,
                                  destination_distance=95, detour_distance=0)
    incompatible.station.tags["fuel:diesel"] = "no"

    def plan(candidates):
        return plan_fuel_stops(
            current_fuel_l=10, tank_capacity_l=40, mileage_kmpl=10, reserve_fraction=0.15,
            station_candidates=candidates, destination_route_distance_km=100, fuel_type="diesel",
        )

    confirmed = plan([unknown, incompatible, compatible])
    assert confirmed.recommendations[0].station == compatible.station
    assert not confirmed.warnings
    assert not plan([incompatible]).recommendations
    fallback = plan([incompatible, unknown])
    assert fallback.recommendations[0].station == unknown.station
    assert "Diesel availability at node/1 is unconfirmed" in fallback.warnings[0]
    assert fallback.warnings[0] in fallback.recommendations[0].reason


@pytest.mark.parametrize("fuel_type", [" CNG ", "hydrogen", ""])
def test_unsupported_fuel_disables_planning(fuel_type):
    plan = plan_fuel_stops(
        current_fuel_l=10, tank_capacity_l=40, mileage_kmpl=10, reserve_fraction=0.15,
        station_candidates=[make_candidate("node/1", progress=10, origin_distance=10,
                                           destination_distance=90)],
        destination_route_distance_km=100, fuel_type=fuel_type,
    )
    assert not plan.recommendations
    assert "must not be relied upon" in plan.warnings[0]


def test_required_stop_prefers_lower_detour_over_first_feasible_station():
    later = make_candidate(
        "node/202", progress=80, origin_distance=20, destination_distance=80,
        detour_distance=2.5, detour_seconds=300,
    )
    first = make_candidate(
        "node/201", progress=30, origin_distance=10, destination_distance=90,
        detour_distance=8.6, detour_seconds=180,
    )

    plan = plan_fuel_stops(
        current_fuel_l=10,
        tank_capacity_l=40,
        mileage_kmpl=10,
        reserve_fraction=0.15,
        station_candidates=[first, later],
        destination_route_distance_km=100,
    )

    assert [stop.station.stop_id for stop in plan.recommendations] == ["node/202"]
    assert plan.recommendations[0].stop_kind == "required"
    assert plan.recommendations[0].fuel_on_arrival_l == pytest.approx(8)
    assert plan.recommendations[0].detour_distance_km == 2.5
    assert "Required refuel" in plan.recommendations[0].reason
    assert "refill to tank capacity" in plan.recommendations[0].refill_assumption
    assert plan.warnings == ()


def test_required_stop_ties_use_detour_duration_then_stable_stop_id():
    candidates = [
        make_candidate(
            "node/999", progress=10, origin_distance=10, destination_distance=90,
            detour_distance=4, detour_seconds=300,
        ),
        make_candidate(
            "node/200", progress=20, origin_distance=20, destination_distance=80,
            detour_distance=4, detour_seconds=120,
        ),
        make_candidate(
            "node/100", progress=30, origin_distance=30, destination_distance=70,
            detour_distance=4, detour_seconds=120,
        ),
    ]

    results = [
        plan_fuel_stops(
            current_fuel_l=10,
            tank_capacity_l=40,
            mileage_kmpl=10,
            reserve_fraction=0.15,
            station_candidates=ordering,
            destination_route_distance_km=100,
        )
        for ordering in (candidates, list(reversed(candidates)))
    ]

    assert [[stop.station.stop_id for stop in plan.recommendations] for plan in results] == [
        ["node/100"], ["node/100"]
    ]


def test_required_stop_skips_candidate_that_would_violate_reserve_on_arrival():
    unreachable = make_candidate(
        "node/230", progress=10, origin_distance=50, destination_distance=50,
        detour_distance=0.1,
    )
    reachable = make_candidate(
        "node/231", progress=20, origin_distance=20, destination_distance=80,
        detour_distance=3,
    )

    plan = plan_fuel_stops(
        current_fuel_l=10,
        tank_capacity_l=40,
        mileage_kmpl=10,
        reserve_fraction=0.15,
        station_candidates=[unreachable, reachable],
        destination_route_distance_km=100,
    )

    assert [stop.station.stop_id for stop in plan.recommendations] == ["node/231"]
    assert plan.recommendations[0].fuel_on_arrival_l == pytest.approx(8)


def test_planner_does_not_recommend_unnecessary_required_stops():
    candidate = make_candidate(
        "node/203", progress=20, origin_distance=20, destination_distance=80
    )

    plan = plan_fuel_stops(
        current_fuel_l=30,
        tank_capacity_l=40,
        mileage_kmpl=10,
        reserve_fraction=0.15,
        station_candidates=[candidate],
        destination_route_distance_km=100,
    )

    assert plan.recommendations == ()
    assert plan.warnings == ()


def _optional_plan(early, later, distance=169):
    return plan_fuel_stops(
        current_fuel_l=20, tank_capacity_l=20, mileage_kmpl=10, reserve_fraction=0.15,
        station_candidates=[early, later], destination_route_distance_km=distance,
    )


def test_optional_refill_rejects_audit_reserve_violation():
    # Direct arrival leaves 3.1 L. Even after filling at node/1, arrival
    # would leave only 2.8 L against the 3 L reserve.
    early = make_candidate("node/1", progress=1, origin_distance=1,
                           destination_distance=172, detour_distance=4)
    later = make_candidate("node/2", progress=160, origin_distance=160,
                           destination_distance=9, detour_distance=0)
    assert _optional_plan(early, later).recommendations == ()


@pytest.mark.parametrize("remaining,expected", [(170, False), (121, False), (120, True)])
def test_optional_refill_must_restore_destination_margin(remaining, expected):
    early = make_candidate("node/1", progress=60, origin_distance=179 - remaining,
                           destination_distance=remaining, detour_distance=10)
    later = make_candidate("node/2", progress=160, origin_distance=160,
                           destination_distance=9, detour_distance=0)
    assert bool(_optional_plan(early, later).recommendations) is expected


def test_no_optional_stop_when_direct_destination_already_has_margin():
    early = make_candidate("node/1", progress=60, origin_distance=60, destination_distance=60)
    later = make_candidate("node/2", progress=115, origin_distance=125, destination_distance=5)
    assert not _optional_plan(early, later, distance=120).recommendations


def test_incompatible_later_station_cannot_trigger_optional_early_refill():
    # Refilling early raises destination headroom from 1 km to 60 km.
    early = make_candidate("node/1", progress=60, origin_distance=60, destination_distance=110)
    later = make_candidate("node/2", progress=160, origin_distance=160,
                           destination_distance=9, detour_distance=0)
    (stop,) = _optional_plan(early, later).recommendations
    assert stop.station == early.station and stop.stop_kind == "optional"

    later.station.tags["fuel:petrol"] = "no"
    assert _optional_plan(early, later).recommendations == ()


def test_optional_refill_checks_compatibility_of_both_stations():
    early = make_candidate("node/1", progress=60, origin_distance=60, destination_distance=110)
    later = make_candidate("node/2", progress=160, origin_distance=160, destination_distance=9)
    early.station.tags["fuel:petrol"] = "no"
    assert not _optional_plan(early, later).recommendations
    del early.station.tags["fuel:petrol"]
    plan = _optional_plan(early, later)
    assert "unconfirmed" in plan.recommendations[0].reason
    assert plan.warnings[0] in plan.recommendations[0].reason
    later.station.tags["fuel:petrol"] = "no"
    assert not _optional_plan(early, later).recommendations


def test_planner_recommends_optional_early_refill_for_low_later_headroom():
    early = make_candidate(
        "node/204", progress=150, origin_distance=150, destination_distance=150,
        detour_distance=3, detour_seconds=300,
    )
    later = make_candidate(
        "node/205", progress=290, origin_distance=300, destination_distance=10,
        detour_distance=5, detour_seconds=500,
    )

    plan = plan_fuel_stops(
        current_fuel_l=40,
        tank_capacity_l=45,
        mileage_kmpl=10,
        reserve_fraction=0.15,
        station_candidates=[later, early],
        destination_route_distance_km=300,
        optional_refill_margin_km=50,
    )

    assert [stop.station.stop_id for stop in plan.recommendations] == ["node/204"]
    assert plan.recommendations[0].stop_kind == "optional"
    assert "node/205" in plan.recommendations[0].reason
    assert "50 km" in plan.recommendations[0].reason
    assert "within the 10 km optional detour limit" in plan.recommendations[0].reason


def test_optional_early_refill_rejects_earlier_station_over_detour_limit():
    early = make_candidate(
        "node/214", progress=150, origin_distance=150, destination_distance=150,
        detour_distance=10.01,
    )
    later = make_candidate(
        "node/215", progress=290, origin_distance=300, destination_distance=10,
    )

    plan = plan_fuel_stops(
        current_fuel_l=40,
        tank_capacity_l=45,
        mileage_kmpl=10,
        reserve_fraction=0.15,
        station_candidates=[early, later],
        destination_route_distance_km=300,
    )

    assert plan.recommendations == ()


def test_optional_early_refill_selects_most_convenient_earlier_candidate():
    slower = make_candidate(
        "node/216", progress=100, origin_distance=100, destination_distance=200,
        detour_distance=1, detour_seconds=400,
    )
    quicker = make_candidate(
        "node/217", progress=150, origin_distance=150, destination_distance=150,
        detour_distance=4, detour_seconds=100,
    )
    later = make_candidate(
        "node/218", progress=290, origin_distance=300, destination_distance=10,
    )

    plan = plan_fuel_stops(
        current_fuel_l=40,
        tank_capacity_l=45,
        mileage_kmpl=10,
        reserve_fraction=0.15,
        station_candidates=[slower, later, quicker],
        destination_route_distance_km=300,
        max_optional_detour_km=5,
    )

    assert [stop.station.stop_id for stop in plan.recommendations] == ["node/217"]


def test_optional_early_refill_preserves_negative_detour_value():
    early = make_candidate(
        "node/219", progress=150, origin_distance=150, destination_distance=150,
        detour_distance=-0.61,
    )
    later = make_candidate(
        "node/220", progress=290, origin_distance=300, destination_distance=10,
    )

    plan = plan_fuel_stops(
        current_fuel_l=40,
        tank_capacity_l=45,
        mileage_kmpl=10,
        reserve_fraction=0.15,
        station_candidates=[early, later],
        destination_route_distance_km=300,
        max_optional_detour_km=10,
    )

    assert plan.recommendations[0].detour_distance_km == -0.61


def test_optional_early_refill_requires_corridor_eligible_earlier_candidate():
    earlier_outside = make_candidate(
        "node/221", progress=150, origin_distance=150, destination_distance=150,
        eligible=False,
    )
    later = make_candidate(
        "node/222", progress=290, origin_distance=300, destination_distance=10,
    )

    plan = plan_fuel_stops(
        current_fuel_l=40,
        tank_capacity_l=45,
        mileage_kmpl=10,
        reserve_fraction=0.15,
        station_candidates=[earlier_outside, later],
        destination_route_distance_km=300,
    )

    assert plan.recommendations == ()


def test_planner_skips_unreachable_and_corridor_ineligible_stations():
    unreachable = make_candidate(
        "node/206", progress=10, origin_distance=41, destination_distance=60
    )
    outside_corridor = make_candidate(
        "node/207", progress=20, origin_distance=20, destination_distance=60,
        eligible=False,
    )

    plan = plan_fuel_stops(
        current_fuel_l=10,
        tank_capacity_l=40,
        mileage_kmpl=10,
        reserve_fraction=0.15,
        station_candidates=[unreachable, outside_corridor],
        destination_route_distance_km=100,
    )

    assert plan.recommendations == ()
    assert any("does not establish" in warning for warning in plan.warnings)


def test_planner_warns_when_next_station_leg_distance_is_missing():
    first = make_candidate(
        "node/208", progress=30, origin_distance=30, destination_distance=200
    )
    second = make_candidate(
        "node/209", progress=120, origin_distance=50, destination_distance=50
    )

    plan = plan_fuel_stops(
        current_fuel_l=5,
        tank_capacity_l=10,
        mileage_kmpl=10,
        reserve_fraction=0.15,
        station_candidates=[first, second],
        destination_route_distance_km=230,
    )

    assert [stop.station.stop_id for stop in plan.recommendations] == ["node/208"]
    assert any("distance node/208 -> node/209 is missing" in warning for warning in plan.warnings)


def test_planner_uses_measured_station_to_station_distances_for_multiple_stops():
    first = make_candidate(
        "node/210", progress=30, origin_distance=30, destination_distance=200
    )
    second = make_candidate(
        "node/211", progress=100, origin_distance=140, destination_distance=100
    )
    third = make_candidate(
        "node/212", progress=160, origin_distance=200, destination_distance=50
    )

    plan = plan_fuel_stops(
        current_fuel_l=5,
        tank_capacity_l=10,
        mileage_kmpl=10,
        reserve_fraction=0.15,
        station_candidates=[third, second, first],
        destination_route_distance_km=230,
        station_to_station_distances_km={
            ("node/210", "node/211"): 70,
            ("node/211", "node/212"): 60,
        },
    )

    assert [stop.station.stop_id for stop in plan.recommendations] == [
        "node/210", "node/211", "node/212"
    ]
    assert all(stop.stop_kind == "required" for stop in plan.recommendations)
    assert plan.warnings == ()


def test_planner_accepts_exact_reserve_boundary_for_required_station():
    station = make_candidate(
        "node/213", progress=40, origin_distance=40, destination_distance=60
    )

    plan = plan_fuel_stops(
        current_fuel_l=10,
        tank_capacity_l=40,
        mileage_kmpl=10,
        reserve_fraction=0.15,
        station_candidates=[station],
        destination_route_distance_km=100,
    )

    assert len(plan.recommendations) == 1
    assert plan.recommendations[0].fuel_on_arrival_l == pytest.approx(6)


@pytest.mark.parametrize(
    "margin",
    [True, "50", -1, 24.99, float("nan"), float("inf")],
)
def test_planner_rejects_invalid_optional_refill_margin(margin):
    with pytest.raises(ValueError):
        plan_fuel_stops(
            current_fuel_l=20,
            tank_capacity_l=40,
            mileage_kmpl=10,
            reserve_fraction=0.15,
            station_candidates=[],
            destination_route_distance_km=100,
            optional_refill_margin_km=margin,
        )


@pytest.mark.parametrize("max_detour", [True, "10", -0.1, float("nan"), float("inf")])
def test_planner_rejects_invalid_maximum_optional_detour(max_detour):
    with pytest.raises(ValueError):
        plan_fuel_stops(
            current_fuel_l=20,
            tank_capacity_l=40,
            mileage_kmpl=10,
            reserve_fraction=0.15,
            station_candidates=[],
            destination_route_distance_km=100,
            max_optional_detour_km=max_detour,
        )


@pytest.mark.parametrize("fuel,route,remaining,expected", [
    ("petrol", 30, 10, "not_required"),
    ("diesel", 500, 200, "complete"),
    ("petrol", 500, 500, "partial"),
    ("cng", 500, 200, "unsupported"),
])
def test_completion_status(fuel, route, remaining, expected):
    candidate = make_candidate("node/1", progress=20, origin_distance=20,
                               destination_distance=remaining)
    plan = plan_fuel_stops(current_fuel_l=10, tank_capacity_l=40, mileage_kmpl=10,
                           reserve_fraction=0.15, destination_route_distance_km=route,
                           station_candidates=[candidate], fuel_type=fuel)
    assert plan.status == expected
