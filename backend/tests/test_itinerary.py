from dataclasses import replace

import pytest

from app.itinerary import (
    MAX_NON_FUEL_ITINERARY_STOPS,
    MAX_ITINERARY_SHORTLIST,
    ItineraryCandidate,
    attach_table_detours,
    build_itinerary_shortlist,
    build_itinerary,
    build_measured_itinerary,
    select_measured_itinerary_candidates,
    select_balanced_itinerary_candidates,
)
from app.places import OSMPlace
from app.routing import RouteTableResult, RouteTableWaypoint


GEOMETRY = {
    "type": "LineString",
    "coordinates": [[72.8777, 19.0760], [73.8278, 15.4909]],
}


def place(osm_id: int, fraction: float, category: str = "restaurant") -> OSMPlace:
    return OSMPlace(
        stop_id=f"node/{osm_id}",
        osm_type="node",
        osm_id=osm_id,
        name=f"Place {osm_id}",
        category=category,
        latitude=19.0760 + (15.4909 - 19.0760) * fraction,
        longitude=72.8777 + (73.8278 - 72.8777) * fraction,
        tags={"category": category},
    )


def test_empty_candidates_return_typed_empty_itinerary():
    itinerary = build_itinerary([], GEOMETRY)

    assert itinerary.stops == []
    assert itinerary.summary


def test_candidates_are_deduplicated_by_stop_id():
    first = place(1, 0.2, "restaurant")
    duplicate = place(1, 0.8, "viewpoint")

    selected = select_balanced_itinerary_candidates([first, duplicate], GEOMETRY)

    assert [candidate.place for candidate in selected] == [first]


def test_stops_are_ordered_by_route_progress_and_identity_tie_breaker():
    places = [place(3, 0.8), place(2, 0.2), place(1, 0.2)]

    itinerary = build_itinerary(places, GEOMETRY)

    assert [stop.stop_id for stop in itinerary.stops] == ["node/1", "node/2", "node/3"]
    assert [stop.sequence for stop in itinerary.stops] == [1, 2, 3]
    assert [stop.route_progress_km for stop in itinerary.stops] == sorted(
        stop.route_progress_km for stop in itinerary.stops
    )


def test_selection_is_capped_at_five_non_fuel_stops():
    places = [place(index + 1, index / 9) for index in range(10)]

    selected = select_balanced_itinerary_candidates(places, GEOMETRY)

    assert len(selected) == MAX_NON_FUEL_ITINERARY_STOPS


def test_balanced_selection_represents_available_categories():
    categories = ("restaurant", "cafe", "viewpoint", "historical_attraction")
    places = [
        place(category_index * 10 + index + 1, index / 9, category)
        for category_index, category in enumerate(categories)
        for index in range(10)
    ]

    selected = select_balanced_itinerary_candidates(places, GEOMETRY)

    assert len(selected) == 5
    assert {candidate.place.category for candidate in selected} == set(categories)


def test_fewer_than_five_candidates_are_all_selected_and_fuel_stays_separate():
    places = [place(1, 0.2, "restaurant"), place(2, 0.8, "fuel")]

    selected = select_balanced_itinerary_candidates(places, GEOMETRY)

    assert [candidate.place.stop_id for candidate in selected] == ["node/1"]


def test_itinerary_stop_detours_are_unknown_not_zero():
    itinerary = build_itinerary([place(1, 0.5)], GEOMETRY)

    assert len(itinerary.stops) == 1
    stop = itinerary.stops[0]
    assert stop.detour_distance_km is None
    assert stop.detour_duration_seconds is None
    assert stop.metadata == {}


def test_measured_itinerary_preserves_only_trimmed_approved_metadata():
    candidate_place = replace(
        place(1, 0.5),
        tags={
            "cuisine": "  konkani  ",
            "historic": " fort ",
            "tourism": " museum ",
            "leisure": " park ",
            "natural": " beach ",
            "description": " Coastal landmark ",
            "amenity": "restaurant",
            "opening_hours": "Mo-Su 09:00-17:00",
            "website": "https://example.test",
        },
    )
    itinerary, over_limit = build_measured_itinerary(
        [ItineraryCandidate(candidate_place, 100, 2.0, 120.0)], 15
    )

    assert over_limit == 0
    assert itinerary.stops[0].metadata == {
        "cuisine": "konkani",
        "historic": "fort",
        "tourism": "museum",
        "leisure": "park",
        "natural": "beach",
        "description": "Coastal landmark",
    }


@pytest.mark.parametrize(
    "tags",
    [
        {},
        {"cuisine": "  ", "description": "\t", "amenity": "cafe"},
        {"amenity": "restaurant", "opening_hours": "Mo-Su 09:00-17:00"},
    ],
)
def test_measured_itinerary_uses_empty_metadata_for_missing_or_blank_tags(tags):
    candidate_place = replace(place(1, 0.5), tags=tags)
    itinerary, _ = build_measured_itinerary(
        [ItineraryCandidate(candidate_place, 100, 2.0, 120.0)], 15
    )

    assert itinerary.stops[0].metadata == {}


def test_measured_itinerary_truncates_long_description():
    candidate_place = replace(
        place(1, 0.5), tags={"description": "x" * 1000}
    )
    itinerary, _ = build_measured_itinerary(
        [ItineraryCandidate(candidate_place, 100, 2.0, 120.0)], 15
    )

    assert itinerary.stops[0].metadata["description"] == "x" * 240

def test_six_categories_with_five_slots_use_deterministic_tie_breaking():
    categories = (
        "restaurant",
        "cafe",
        "viewpoint",
        "historical_attraction",
        "natural_attraction",
        "tourist_attraction",
    )
    places = [
        place(index + 1, 0.5, category)
        for index, category in enumerate(categories)
    ]

    first = select_balanced_itinerary_candidates(places, GEOMETRY)
    second = select_balanced_itinerary_candidates(places, GEOMETRY)

    assert len(first) == 5
    assert [item.place.stop_id for item in first] == [
        item.place.stop_id for item in second
    ]
    # All six medians tie at route progress 0.5, so category name breaks the
    # allocation tie. The first five category names get the five slots; final
    # sequence order is then route progress followed by stop_id.
    assert [item.place.category for item in first] == [
        "restaurant", "cafe", "historical_attraction",
        "natural_attraction", "tourist_attraction",
    ]


@pytest.mark.parametrize("max_stops", [-1, 6, True, 1.5])
def test_invalid_max_stops_are_rejected(max_stops):
    with pytest.raises(ValueError):
        select_balanced_itinerary_candidates([], GEOMETRY, max_stops=max_stops)


def test_shortlist_is_bounded_diverse_and_route_distributed():
    categories = (
        "restaurant", "cafe", "viewpoint", "historical_attraction",
        "natural_attraction", "tourist_attraction",
    )
    places = [
        place(category_index * 100 + index + 1, index / 19, category)
        for category_index, category in enumerate(categories)
        for index in range(20)
    ]

    shortlist = build_itinerary_shortlist(places, GEOMETRY)

    assert len(shortlist) == MAX_ITINERARY_SHORTLIST
    assert {candidate.place.category for candidate in shortlist} == set(categories)
    assert shortlist[0].route_progress_km < 10
    assert shortlist[-1].route_progress_km > 400
    assert [candidate.route_progress_km for candidate in shortlist] == sorted(
        candidate.route_progress_km for candidate in shortlist
    )


ENDPOINTS = {"origin": (72.8, 19), "destination": (73.8, 15)}


def table_waypoints(candidates):
    visits = tuple(RouteTableWaypoint((c.place.longitude, c.place.latitude), 0) for c in candidates)
    return {
        "sources": (RouteTableWaypoint(ENDPOINTS["origin"], 0), *visits),
        "destinations": (*visits, RouteTableWaypoint(ENDPOINTS["destination"], 0)),
    }


def test_table_matrix_mapping_uses_origin_candidate_and_candidate_destination_cells():
    candidates = [
        ItineraryCandidate(place(1, 0.2), 100),
        ItineraryCandidate(place(2, 0.8, "cafe"), 400),
    ]
    table = RouteTableResult(
        distances_km=((120, 130, 0), (140, 150, 160), (170, 180, 110)),
        durations_seconds=((7200, 7800, 0), (8400, 9000, 9600), (10200, 10800, 7200)),
        **table_waypoints(candidates),
    )

    measured, warnings = attach_table_detours(candidates, table, 250, 14_400, **ENDPOINTS)

    assert warnings == []
    assert (measured[0].detour_distance_km, measured[0].detour_duration_seconds) == (30, 2400)
    assert (measured[1].detour_distance_km, measured[1].detour_duration_seconds) == (-10, 600)


def test_null_table_cells_leave_candidate_unvalidated():
    candidate = ItineraryCandidate(place(1, 0.5), 250)
    table = RouteTableResult(
        distances_km=((None, 0), (100, 0)),
        durations_seconds=((None, 0), (6000, 0)),
        **table_waypoints([candidate]),
    )

    measured, warnings = attach_table_detours([candidate], table, 250, 14_400, **ENDPOINTS)

    assert measured == []
    assert len(warnings) == 1
    assert "not detour-validated" in warnings[0]


def test_measured_selection_filters_missing_and_over_limit_detours():
    candidates = [
        ItineraryCandidate(place(1, 0.2, "restaurant"), 100, 3, 14 * 60),
        ItineraryCandidate(place(2, 0.4, "cafe"), 200, 8, 16 * 60),
        ItineraryCandidate(place(3, 0.8, "viewpoint"), 400),
    ]

    selected, over_limit = select_measured_itinerary_candidates(candidates, 15)

    assert [candidate.place.stop_id for candidate in selected] == ["node/1"]
    assert over_limit == 1


@pytest.mark.parametrize("side", ["sources", "destinations"])
@pytest.mark.parametrize("problem", ["missing", "distant", "wrong_distance", "different_roads", "swapped"])
def test_untrusted_table_visit_is_excluded_without_shifting_matrix_indices(side, problem):
    candidates = [ItineraryCandidate(place(i, i / 4), i * 100) for i in (1, 2)]
    waypoints = table_waypoints(candidates)
    entries = list(waypoints[side])
    i = 1 if side == "sources" else 0
    lon, lat = entries[i].location
    entries[i] = {
        "missing": RouteTableWaypoint((lon, lat), None),
        "distant": RouteTableWaypoint((lon + .002, lat), 211),
        "wrong_distance": RouteTableWaypoint((lon, lat), 53),
        "different_roads": RouteTableWaypoint((lon + .0005, lat), 53),
        "swapped": entries[i + 1],
    }[problem]
    waypoints[side] = tuple(entries)
    table = RouteTableResult(((120, 130, 0), (140, 150, 160), (170, 180, 110)),
                             ((7200, 7800, 0), (8400, 9000, 9600), (10200, 10800, 7200)),
                             **waypoints)
    measured, warnings = attach_table_detours(candidates, table, 250, 14_400, **ENDPOINTS)
    assert [c.place.stop_id for c in measured] == ["node/2"]
    assert measured[0].detour_distance_km == -10
    assert len(warnings) == 1 and "road access" in warnings[0]


def test_table_road_access_boundary_and_untrusted_endpoints():
    from pyproj import Geod

    candidate = ItineraryCandidate(place(1, .5), 250)
    point = (candidate.place.longitude, candidate.place.latitude)
    geod = Geod(ellps="WGS84")
    nearby = RouteTableWaypoint(geod.fwd(*point, 90, 149.9)[:2], 150)
    start = RouteTableWaypoint(ENDPOINTS["origin"], 0)
    end = RouteTableWaypoint(ENDPOINTS["destination"], 0)
    table = RouteTableResult(((120, 250), (0, 130)), ((7200, 14400), (0, 7200)),
                             (start, nearby), (nearby, end))
    assert attach_table_detours([candidate], table, 250, 14_400, **ENDPOINTS) == ([replace(
        candidate, detour_distance_km=0, detour_duration_seconds=0)], [])
    for invalid in (replace(table, sources=()), replace(table, destinations=(nearby,)),
                    replace(table, sources=(end, nearby)), replace(table, destinations=(nearby, start))):
        measured, warnings = attach_table_detours([candidate], invalid, 250, 14_400, **ENDPOINTS)
        assert not measured and warnings
