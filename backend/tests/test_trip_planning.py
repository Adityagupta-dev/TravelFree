import asyncio
import logging

import httpx
import pytest

from app import trip_planning
from app.fuel import plan_fuel_stops
from app.places import OSMPlace, OverpassMalformedResponseError, OverpassUnavailableError
from app.routing import OrderedRoute, RoutingMalformedResponseError, RouteTableResult, RouteTableWaypoint, RoutingUnavailableError
from app.schemas import CombinedRouteGeometry, TripPlanRequest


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
    "waypoints": [
        {"location": [72.878, 19.076], "distance": 20.0},
        {"location": [73.828, 15.491], "distance": 30.0},
    ],
}


def request() -> TripPlanRequest:
    return TripPlanRequest(
        origin="Mumbai",
        destination="Panaji",
        vehicle={
            "mileage_kmpl": 20,
            "tank_capacity_l": 50,
            "current_fuel_l": 10,
        },
    )


def station(osm_id: int, fraction: float, *, offset: float = 0.0) -> OSMPlace:
    lon = 72.8777 + (73.8278 - 72.8777) * fraction
    lat = 19.0760 + (15.4909 - 19.0760) * fraction
    return OSMPlace(
        stop_id=f"node/{osm_id}",
        osm_type="node",
        osm_id=osm_id,
        name=f"Fuel {osm_id}",
        category="fuel",
        latitude=lat + offset,
        longitude=lon,
        tags={"amenity": "fuel"},
    )


def categorized_place(osm_id: int, fraction: float, category: str) -> OSMPlace:
    place = station(osm_id, fraction)
    return OSMPlace(
        stop_id=place.stop_id,
        osm_type=place.osm_type,
        osm_id=place.osm_id,
        name=f"{category} {osm_id}",
        category=category,
        latitude=place.latitude,
        longitude=place.longitude,
        tags={"category": category},
    )


def table_for_request(coordinates, sources, destinations, *, null_stations=(), null_pairs=()):
    station_count = len(coordinates) - 2
    distances = [[None for _ in destinations] for _ in sources]
    durations = [[None for _ in destinations] for _ in sources]

    for source_row, source_index in enumerate(sources):
        for destination_column, destination_index in enumerate(destinations):
            if source_index == 0 and 1 <= destination_index <= station_count:
                station_index = destination_index
                distances[source_row][destination_column] = (
                    None if station_index in null_stations else 250.0
                )
                durations[source_row][destination_column] = (
                    None if station_index in null_stations else 15000.0
                )
            elif source_index == 0 and destination_index == station_count + 1:
                distances[source_row][destination_column] = 541.0
                durations[source_row][destination_column] = 30000.0
            elif 1 <= source_index <= station_count and destination_index == station_count + 1:
                distances[source_row][destination_column] = (
                    None if source_index in null_stations else 295.0
                )
                durations[source_row][destination_column] = (
                    None if source_index in null_stations else 15200.0
                )
            elif 1 <= source_index <= station_count and 1 <= destination_index <= station_count:
                pair = (source_index, destination_index)
                if source_index < destination_index and pair not in null_pairs:
                    distances[source_row][destination_column] = 250.0
                    durations[source_row][destination_column] = 15000.0
                elif source_index == destination_index:
                    distances[source_row][destination_column] = 0.0
                    durations[source_row][destination_column] = 0.0

    source_waypoints = tuple(
        RouteTableWaypoint(tuple(coordinates[index]), 0.0) for index in sources
    )
    destination_waypoints = tuple(
        RouteTableWaypoint(tuple(coordinates[index]), 0.0) for index in destinations
    )
    return RouteTableResult(
        distances_km=tuple(tuple(row) for row in distances),
        durations_seconds=tuple(tuple(row) for row in durations),
        sources=source_waypoints,
        destinations=destination_waypoints,
    )


async def setup_mocks(monkeypatch, places, table_call=None):
    async def mock_ordered(coordinates):
        return measured_route(coordinates, (20.0,) * (len(coordinates) - 1))

    monkeypatch.setattr(trip_planning, "get_ordered_route", mock_ordered)
    monkeypatch.setattr(trip_planning, "get_route", lambda *_: _return(ROUTE))
    monkeypatch.setattr(trip_planning, "discover_places", lambda *_: _return(places))

    async def default_table(coordinates, sources, destinations):
        return table_for_request(coordinates, sources, destinations)

    monkeypatch.setattr(
        trip_planning,
        "get_route_table",
        table_call or default_table,
    )


async def _return(value):
    return value


def test_response_selection_matches_scalar_order_and_ties():
    places = [station(4, 0.5), station(2, 0.5), station(1, 0), station(3, 1),
              station(5, 0.25), station(6, 0.75)]
    places.extend([places[0], station(7, 0.1)])
    route = trip_planning.project_geometry(trip_planning.geojson_to_linestring(GEOMETRY))
    distinct = list({place.stop_id: place for place in places}.values())
    ordered = sorted(distinct, key=lambda p: (trip_planning.route_progress_km(route, p), p.stop_id))
    expected = [ordered[round(i * (len(ordered) - 1) / 3)] for i in range(4)]
    actual = trip_planning.select_places_for_response(places, GEOMETRY, limit=4)
    assert actual == expected
    assert all(a is b for a, b in zip(actual, expected))
    assert trip_planning.select_places_for_response([], {}, limit=4) == []
    assert trip_planning.select_places_for_response(places, {}, limit=20) == distinct
    assert trip_planning.select_places_for_response(places, GEOMETRY, limit=1) == ordered[:1]


def test_response_selection_preserves_all_24_viewpoints_when_capacity_allows():
    places = [categorized_place(index + 1, index / 119, "restaurant") for index in range(100)]
    places.extend(categorized_place(1000 + index, index / 23, "viewpoint") for index in range(24))

    selected = trip_planning.select_places_for_response(places, GEOMETRY, limit=100)

    assert len(selected) == 100
    assert sum(place.category == "viewpoint" for place in selected) == 24


def test_response_selection_represents_every_available_category():
    categories = (
        "fuel", "restaurant", "cafe", "viewpoint",
        "historical_attraction", "natural_attraction", "tourist_attraction",
    )
    places = [categorized_place(category_index * 20 + index, index / 19, category)
              for category_index, category in enumerate(categories)
              for index in range(20)]

    selected = trip_planning.select_places_for_response(places, GEOMETRY, limit=14)

    assert len(selected) == 14
    assert {place.category for place in selected} == set(categories)
    assert {category: sum(place.category == category for place in selected)
            for category in categories} == {category: 2 for category in categories}


def test_response_selection_keeps_all_fuel_when_other_categories_still_fit():
    places = [categorized_place(index + 1, index / 19, "fuel") for index in range(20)]
    places.extend(categorized_place(100 + index, index / 99, "restaurant") for index in range(100))
    places.extend(categorized_place(300 + index, index / 99, "cafe") for index in range(100))
    places.extend(categorized_place(500 + index, index / 99, "viewpoint") for index in range(100))

    selected = trip_planning.select_places_for_response(places, GEOMETRY, limit=100)

    assert len(selected) == 100
    assert sum(place.category == "fuel" for place in selected) == 20
    assert {place.category for place in selected} == {"fuel", "restaurant", "cafe", "viewpoint"}


def test_response_selection_redistributes_capacity_from_small_categories():
    places = [categorized_place(index + 1, index / 1, "cafe") for index in range(2)]
    places.extend(categorized_place(100 + index, index / 49, "restaurant") for index in range(50))
    places.extend(categorized_place(200 + index, index / 49, "viewpoint") for index in range(50))

    selected = trip_planning.select_places_for_response(places, GEOMETRY, limit=12)
    counts = {category: sum(place.category == category for place in selected)
              for category in ("cafe", "restaurant", "viewpoint")}

    assert counts == {"cafe": 2, "restaurant": 5, "viewpoint": 5}


def test_response_selection_skips_empty_categories_and_redistributes_exhausted_slots():
    categories = {
        "fuel": 1,
        "restaurant": 30,
        "viewpoint": 2,
        "historical_attraction": 30,
        "natural_attraction": 1,
        "tourist_attraction": 30,
    }
    places = [categorized_place(category_index * 100 + index + 1,
                                index / max(1, count - 1), category)
              for category_index, (category, count) in enumerate(categories.items())
              for index in range(count)]

    selected = trip_planning.select_places_for_response(places, GEOMETRY, limit=20)
    selected_counts = {category: sum(place.category == category for place in selected)
                       for category in categories}

    assert len(selected) == 20
    assert selected_counts["fuel"] == 1
    assert selected_counts["viewpoint"] == 2
    assert selected_counts["natural_attraction"] == 1
    assert "cafe" not in selected_counts
    assert all(selected_counts[category] > 0 for category in categories)


def test_response_selection_enforces_limit_and_is_deterministic():
    places = [categorized_place(index + 1, index / 199, category)
              for index, category in enumerate(
                  ["fuel"] * 40 + ["restaurant"] * 40 + ["cafe"] * 30 + ["viewpoint"] * 30
                  + ["historical_attraction"] * 20 + ["natural_attraction"] * 20
                  + ["tourist_attraction"] * 20
              )]

    first = trip_planning.select_places_for_response(places, GEOMETRY, limit=100)
    second = trip_planning.select_places_for_response(places, GEOMETRY, limit=100)

    assert len(first) == 100
    assert len(places) > 100
    assert {place.category for place in first} == {
        "fuel", "restaurant", "cafe", "viewpoint", "historical_attraction",
        "natural_attraction", "tourist_attraction",
    }
    assert [place.stop_id for place in first] == [place.stop_id for place in second]


def test_response_selection_distributes_each_category_across_route():
    places = [categorized_place(index + 1, index / 100, "restaurant") for index in range(101)]

    selected = trip_planning.select_places_for_response(places, GEOMETRY, limit=10)
    route = trip_planning.project_geometry(trip_planning.geojson_to_linestring(GEOMETRY))
    selected_progress = [trip_planning.route_progress_km(route, place) for place in selected]

    assert selected_progress[0] < 1
    assert selected_progress[-1] > route.length / 1000 - 1
    assert max(right - left for left, right in zip(selected_progress, selected_progress[1:])) < route.length / 1000 / 5


def test_response_selection_deduplicates_by_stop_id_and_handles_empty_input():
    first = categorized_place(1, 0.1, "viewpoint")
    duplicate = categorized_place(1, 0.9, "restaurant")

    assert trip_planning.select_places_for_response([first, duplicate], GEOMETRY, limit=10) == [first]
    assert trip_planning.select_places_for_response([], GEOMETRY, limit=10) == []


@pytest.mark.asyncio
async def test_successful_orchestration_builds_candidates_and_measures_adjacent_pair(monkeypatch):
    places = [station(1, 0.3), station(2, 0.7)]
    await setup_mocks(monkeypatch, places)
    captured = {}

    def fake_planner(**kwargs):
        captured.update(kwargs)
        return plan_fuel_stops(**kwargs)

    monkeypatch.setattr(trip_planning, "plan_fuel_stops", fake_planner)
    result = await trip_planning.plan_trip(request())

    assert result.places_discovery_status == "available"
    assert result.evaluated_station_ids == ("node/1", "node/2")
    assert len(captured["station_candidates"]) == 2
    assert captured["station_candidates"][0].corridor_eligible is True
    assert captured["station_candidates"][0].origin_to_station_driving_distance_km == 250
    assert captured["station_candidates"][0].station_to_destination_driving_distance_km == 295
    assert captured["station_candidates"][0].detour_distance_km == 4
    assert captured["station_candidates"][0].detour_duration_seconds == 200
    assert captured["station_to_station_distances_km"] == {("node/1", "node/2"): 250}


@pytest.mark.asyncio
async def test_itinerary_uses_only_corridor_places_and_keeps_fuel_separate(monkeypatch):
    inside = categorized_place(1, 0.35, "restaurant")
    outside = OSMPlace(
        stop_id="node/2",
        osm_type="node",
        osm_id=2,
        name="Outside",
        category="viewpoint",
        latitude=inside.latitude,
        longitude=inside.longitude + 0.2,
        tags={"tourism": "viewpoint"},
    )
    fuel = station(3, 0.65)
    await setup_mocks(monkeypatch, [inside, outside, fuel])

    result = await trip_planning.plan_trip(request())

    # The API's existing discovered-place collection remains unchanged.
    assert result.places == (inside, outside, fuel)
    assert [stop.stop_id for stop in result.itinerary.stops] == [inside.stop_id]
    assert all(stop.category != "fuel" for stop in result.itinerary.stops)
    assert result.evaluated_station_ids == ("node/3",)


@pytest.mark.asyncio
async def test_itinerary_uses_one_table_request_for_all_shortlist_candidates(monkeypatch):
    places = [
        categorized_place(1, 0.2, "restaurant"),
        categorized_place(2, 0.8, "viewpoint"),
    ]
    calls = []
    await setup_mocks(monkeypatch, places)

    async def capture_table(coordinates, sources, destinations):
        calls.append((coordinates, sources, destinations))
        return table_for_request(coordinates, sources, destinations)

    monkeypatch.setattr(trip_planning, "get_route_table", capture_table)
    result = await trip_planning.plan_trip(request())

    assert len(calls) == 1
    coordinates, sources, destinations = calls[0]
    assert len(coordinates) == 4
    assert sources == [0, 1, 2]
    assert destinations == [1, 2, 3]
    assert len(result.itinerary.stops) == 2
    assert all(stop.detour_distance_km is not None for stop in result.itinerary.stops)
    assert result.itinerary_status == "selected"
    assert result.validation_status == "valid"
    assert all(stop.detour_duration_seconds is not None for stop in result.itinerary.stops)


@pytest.mark.asyncio
async def test_itinerary_table_failure_is_warning_and_does_not_fail_trip(monkeypatch):
    await setup_mocks(monkeypatch, [categorized_place(1, 0.5, "restaurant")])

    async def failed_table(*_args):
        raise RoutingUnavailableError("test Table outage")

    monkeypatch.setattr(trip_planning, "get_route_table", failed_table)
    result = await trip_planning.plan_trip(request())

    assert result.places_discovery_status == "available"
    assert result.itinerary.stops == []
    assert "OSRM Table request was unavailable" in result.itinerary.summary
    assert any("Itinerary detours could not be validated" in warning
               for warning in result.warnings)


@pytest.mark.asyncio
async def test_performance_logs_include_stage_timings_and_osrm_request_counts(monkeypatch, caplog):
    await setup_mocks(monkeypatch, [station(1, 0.5)])

    geo_logger = logging.getLogger("app.geo")
    prior_geo_level = geo_logger.level
    geo_logger.setLevel(logging.INFO)
    geo_logger.addHandler(caplog.handler)
    try:
        with caplog.at_level(logging.INFO, logger=trip_planning.__name__):
            await trip_planning.plan_trip(request())
    finally:
        geo_logger.removeHandler(caplog.handler)
        geo_logger.setLevel(prior_geo_level)

    messages = [record.getMessage() for record in caplog.records]
    for stage in (
        "original_route_retrieval",
        "places_discovery",
        "geojson_to_linestring",
        "route_projection",
        "corridor_creation",
        "place_projection",
        "spatial_filtering",
        "route_progress_calculation",
        "fuel_station_table_request",
        "fuel_station_matrix_evaluations",
        "station_to_station_matrix_mapping",
        "fuel_planner_execution",
    ):
        stage_logs = [message for message in messages if f"stage={stage} " in message]
        assert stage_logs
        assert all("duration_seconds=" in message for message in stage_logs)

    geojson_log = next(message for message in messages if "stage=geojson_to_linestring " in message)
    assert "input_coordinates=2" in geojson_log
    assert "output_geometries=1" in geojson_log
    overpass_log = next(message for message in messages if "stage=places_discovery " in message)
    assert "discovered_places=1" in overpass_log
    place_projection_log = next(
        message for message in messages if "stage=place_projection " in message
    )
    assert "input_places=1" in place_projection_log
    assert "projected_points=1" in place_projection_log
    filtering_log = next(message for message in messages if "stage=spatial_filtering " in message)
    assert "input_points=1" in filtering_log
    assert "retained_places=1" in filtering_log
    progress_log = next(
        message for message in messages if "stage=route_progress_calculation " in message
    )
    assert "fuel_candidates_processed=1" in progress_log
    assert "route_progress_values=1" in progress_log

    matrix_request_logs = [
        message for message in messages if "stage=fuel_station_table_request " in message
    ]
    assert len(matrix_request_logs) == 1
    assert "osrm_requests=1" in matrix_request_logs[0]
    total_log = next(message for message in messages if "trip_planning total_duration_seconds=" in message)
    assert "osrm_requests_original_route=1" in total_log
    assert "osrm_requests_route_table=1" in total_log


@pytest.mark.asyncio
async def test_no_fuel_stations_returns_planner_warning(monkeypatch):
    await setup_mocks(monkeypatch, [])
    result = await trip_planning.plan_trip(request())
    assert result.evaluated_station_ids == ()
    assert result.fuel_plan.warnings
    assert "does not establish" in result.fuel_plan.warnings[0]


@pytest.mark.asyncio
async def test_no_stations_inside_corridor_returns_no_candidates(monkeypatch):
    await setup_mocks(monkeypatch, [station(1, 0.5, offset=1.0)])
    result = await trip_planning.plan_trip(request())
    assert result.evaluated_station_ids == ()
    assert result.fuel_plan.warnings


@pytest.mark.asyncio
async def test_failed_candidate_is_skipped_and_remaining_candidates_reach_planner(monkeypatch):
    await setup_mocks(monkeypatch, [station(1, 0.2), station(2, 0.5), station(3, 0.8)])

    async def one_null_station(coordinates, sources, destinations):
        return table_for_request(
            coordinates, sources, destinations, null_stations=(2,)
        )

    monkeypatch.setattr(trip_planning, "get_route_table", one_null_station)
    captured = {}

    def fake_planner(**kwargs):
        captured.update(kwargs)
        return plan_fuel_stops(**kwargs)

    monkeypatch.setattr(trip_planning, "plan_fuel_stops", fake_planner)
    result = await trip_planning.plan_trip(request())

    assert result.evaluated_station_ids == ("node/1", "node/3")
    assert tuple(candidate.station.stop_id for candidate in captured["station_candidates"]) == (
        "node/1", "node/3"
    )
    assert len(result.warnings) == 1
    assert "node/2" in result.warnings[0]
    assert "null" in result.warnings[0]
    assert captured["station_to_station_distances_km"] == {
        ("node/1", "node/3"): 250.0
    }


@pytest.mark.asyncio
async def test_all_candidate_evaluations_fail_returns_plan_with_warnings(monkeypatch):
    await setup_mocks(monkeypatch, [station(1, 0.3), station(2, 0.7)])

    async def all_null(coordinates, sources, destinations):
        return table_for_request(
            coordinates, sources, destinations, null_stations=(1, 2)
        )

    monkeypatch.setattr(trip_planning, "get_route_table", all_null)
    captured = {}

    def fake_planner(**kwargs):
        captured.update(kwargs)
        return plan_fuel_stops(**kwargs)

    monkeypatch.setattr(trip_planning, "plan_fuel_stops", fake_planner)
    result = await trip_planning.plan_trip(request())

    assert result.evaluated_station_ids == ()
    assert captured["station_candidates"] == []
    assert len(result.warnings) == 2
    assert any("node/1" in warning for warning in result.warnings)
    assert any("node/2" in warning for warning in result.warnings)
    assert result.fuel_plan.status == "unavailable"
    assert "No corridor-eligible" in result.fuel_plan.warnings[0]


@pytest.mark.asyncio
async def test_table_provider_failure_preserves_per_station_warning_behavior(monkeypatch):
    await setup_mocks(monkeypatch, [station(1, 0.3), station(2, 0.7)])

    async def fail_table(coordinates, sources, destinations):
        raise RoutingUnavailableError("Table service unavailable")

    monkeypatch.setattr(trip_planning, "get_route_table", fail_table)
    result = await trip_planning.plan_trip(request())

    assert result.evaluated_station_ids == ()
    assert len(result.warnings) == 2
    assert all("Table service was unavailable" in warning for warning in result.warnings)
    assert "node/1" in result.warnings[0]
    assert "node/2" in result.warnings[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("message", [
    "Overpass returned HTTP status 502.",
    "Overpass request timed out.",
    "Overpass request failed.",
])
@pytest.mark.parametrize("current_fuel", [10, 50])
async def test_overpass_unavailable_returns_partial_plan_without_station_table(
    monkeypatch, message, current_fuel
):
    async def fail(*args):
        raise OverpassUnavailableError(message)

    async def unexpected_table(*args):
        pytest.fail("No station table should be requested without discovered stations")

    monkeypatch.setattr(trip_planning, "get_route", lambda *_: _return(ROUTE))
    monkeypatch.setattr(trip_planning, "discover_places", fail)
    monkeypatch.setattr(trip_planning, "get_route_table", unexpected_table)
    trip_request = request()
    trip_request.vehicle.current_fuel_l = current_fuel
    result = await trip_planning.plan_trip(trip_request)
    assert result.route == ROUTE
    assert result.itinerary_status == "unavailable"
    assert result.places_discovery_status == "unavailable"
    assert result.places == ()
    assert result.evaluated_station_ids == ()
    assert result.fuel_plan.recommendations == ()
    assert result.fuel_calculation == trip_planning.calculate_fuel(
        distance_km=ROUTE["distance_km"], mileage_kmpl=20,
        tank_capacity_l=50, current_fuel_l=current_fuel,
    )
    assert result.warnings == (
        "Place discovery is unavailable. Fuel-stop recommendations cannot be "
        "established from mapped stations. Verify fuel availability before travelling.",
    )
    if current_fuel == 10:
        assert result.fuel_plan.warnings
        assert "does not establish" in result.fuel_plan.warnings[0]
    else:
        assert result.fuel_plan.warnings == ()


@pytest.mark.asyncio
async def test_empty_successful_discovery_is_available(monkeypatch):
    await setup_mocks(monkeypatch, [])
    result = await trip_planning.plan_trip(request())
    assert result.places_discovery_status == "available"
    assert result.warnings == ()


@pytest.mark.asyncio
async def test_later_segment_failure_discards_partial_discovery_and_skips_table(monkeypatch):
    monkeypatch.delenv("TRAVELFREE_OSM_DATABASE", raising=False)
    monkeypatch.setenv("TRAVELFREE_OVERPASS_FALLBACK", "true")
    monkeypatch.setattr(trip_planning, "get_route", lambda *_: _return(ROUTE))
    monkeypatch.setattr("app.geo.route_segment_bboxes", lambda geometry: [(18, 72, 19, 73)] * 2)
    requests = []

    def respond(request):
        requests.append(request)
        if len(requests) == 2:
            return httpx.Response(502)
        return httpx.Response(200, json={"elements": [
            {"type": "node", "id": 1, "lat": 19, "lon": 72.9, "tags": {"amenity": "fuel"}},
        ]})

    client_class = httpx.AsyncClient
    monkeypatch.setattr(
        "app.places.httpx.AsyncClient",
        lambda **kwargs: client_class(transport=httpx.MockTransport(respond), **kwargs),
    )

    async def unexpected_table(*args):
        pytest.fail("No table request should be made after segment failure")

    monkeypatch.setattr(trip_planning, "get_route_table", unexpected_table)
    result = await trip_planning.plan_trip(request())
    assert len(requests) == 2
    assert result.route == ROUTE
    assert result.places == ()
    assert result.itinerary_status == "unavailable"
    assert result.places_discovery_status == "unavailable"
    assert result.evaluated_station_ids == ()
    assert result.fuel_plan.recommendations == ()
    assert result.itinerary.stops == []
    assert any("Place discovery is unavailable" in warning for warning in result.warnings)


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [
    OverpassMalformedResponseError("Invalid provider data"),
    ValueError("Unexpected programming error"),
])
async def test_discovery_non_availability_errors_propagate(monkeypatch, error):
    async def fail(*args):
        raise error

    monkeypatch.setattr(trip_planning, "get_route", lambda *_: _return(ROUTE))
    monkeypatch.setattr(trip_planning, "discover_places", fail)
    with pytest.raises(type(error), match=str(error)):
        await trip_planning.plan_trip(request())


@pytest.mark.asyncio
async def test_diesel_filter_precedes_table_and_preserves_unknown_fallback(monkeypatch):
    trip = request()
    trip.vehicle.fuel_type = " DIESEL "
    trip.vehicle.current_fuel_l = 25
    places = [station(i, i / 12) for i in range(1, 12)]
    places[0].tags["Fuel:Diesel"] = " NO "
    places[-1].tags["fuel:diesel"] = "yes"
    calls = []

    async def measure(coordinates, sources, destinations):
        calls.append(coordinates[1:-1])
        return table_for_request(coordinates, sources, destinations)

    await setup_mocks(monkeypatch, places, measure)
    result = await trip_planning.plan_trip(trip)
    assert calls == [[(p.longitude, p.latitude) for p in places[1:]]]
    assert result.evaluated_station_ids == tuple(p.stop_id for p in places[1:])
    assert result.fuel_plan.recommendations[0].station == places[-1]
    assert not result.fuel_plan.warnings

    places[-1].tags["fuel:diesel"] = "no"
    fallback = await trip_planning.plan_trip(trip)
    assert fallback.fuel_plan.recommendations[0].station in places[1:-1]
    assert "Diesel availability" in fallback.fuel_plan.warnings[0]


@pytest.mark.asyncio
async def test_capped_sample_prefers_local_confirmed_station(monkeypatch):
    places = [station(i, i / 31) for i in range(1, 31)]
    places[1].tags["fuel:petrol"] = "yes"
    await setup_mocks(monkeypatch, places)
    result = await trip_planning.plan_trip(request())
    assert len(set(result.evaluated_station_ids)) == 10
    assert result.evaluated_station_ids[0] == "node/2"
    assert result.evaluated_station_ids[-1] == "node/30"


@pytest.mark.asyncio
@pytest.mark.parametrize("fuel_type", [" CnG ", "electric", ""])
async def test_unsupported_fuel_skips_fuel_table_and_planner(monkeypatch, fuel_type):
    trip = request()
    trip.vehicle.fuel_type = fuel_type
    cafe = categorized_place(2, 0.5, "cafe")
    calls = []

    async def measure(coordinates, sources, destinations):
        calls.append(coordinates[1:-1])
        return table_for_request(coordinates, sources, destinations)

    await setup_mocks(monkeypatch, [station(1, 0.2), cafe], measure)
    monkeypatch.setattr(trip_planning, "plan_fuel_stops", lambda **kw: pytest.fail("fuel planner ran"))
    result = await trip_planning.plan_trip(trip)
    assert calls == [[(cafe.longitude, cafe.latitude)]]
    assert result.route == ROUTE
    assert [stop.stop_id for stop in result.itinerary.stops] == [cafe.stop_id]
    assert result.evaluated_station_ids == ()
    assert result.fuel_plan.recommendations == ()
    assert "litre-based fuel analysis is unsupported and must not be relied upon" in result.fuel_plan.warnings[0]


@pytest.mark.asyncio
async def test_candidate_selection_is_capped_at_ten_and_distributed(monkeypatch):
    places = [station(index + 1, index / 29) for index in range(30)]
    await setup_mocks(monkeypatch, places)
    table_calls = []

    async def count_calls(coordinates, sources, destinations):
        table_calls.append((coordinates, sources, destinations))
        return table_for_request(coordinates, sources, destinations)

    monkeypatch.setattr(trip_planning, "get_route_table", count_calls)
    result = await trip_planning.plan_trip(request())
    assert len(result.evaluated_station_ids) == 10
    assert result.evaluated_station_ids[0] == "node/1"
    assert result.evaluated_station_ids[-1] == "node/30"
    projected_route = trip_planning.project_geometry(
        trip_planning.geojson_to_linestring(GEOMETRY)
    )
    progress_by_id = {
        f"node/{index + 1}": trip_planning.route_progress_km(
            projected_route, station(index + 1, index / 29)
        )
        for index in range(30)
    }
    selected_progress = [progress_by_id[stop_id] for stop_id in result.evaluated_station_ids]
    assert selected_progress[0] == pytest.approx(min(progress_by_id.values()))
    assert selected_progress[-1] == pytest.approx(max(progress_by_id.values()))
    selected_indices = [int(stop_id.split("/")[1]) - 1 for stop_id in result.evaluated_station_ids]
    index_gaps = [right - left for left, right in zip(selected_indices, selected_indices[1:])]
    assert max(index_gaps) - min(index_gaps) <= 1
    assert len(table_calls) == 1
    coordinates, sources, destinations = table_calls[0]
    assert len(coordinates) == 12
    assert sources == list(range(11))
    assert destinations == list(range(1, 12))


@pytest.mark.asyncio
async def test_failed_pair_measurement_is_omitted_and_reported_without_inventing(monkeypatch):
    await setup_mocks(monkeypatch, [station(1, 0.2), station(2, 0.5), station(3, 0.8)])

    async def null_first_pair(coordinates, sources, destinations):
        return table_for_request(
            coordinates, sources, destinations, null_pairs=((1, 2),)
        )

    monkeypatch.setattr(trip_planning, "get_route_table", null_first_pair)
    captured = {}

    def fake_planner(**kwargs):
        captured.update(kwargs)
        return plan_fuel_stops(**kwargs)

    monkeypatch.setattr(trip_planning, "plan_fuel_stops", fake_planner)
    result = await trip_planning.plan_trip(request())
    assert captured["station_to_station_distances_km"] == {
        ("node/1", "node/3"): 250.0,
        ("node/2", "node/3"): 250.0,
    }
    assert len(result.warnings) == 1
    assert "node/1" in result.warnings[0] and "node/2" in result.warnings[0]


@pytest.mark.asyncio
async def test_table_matrix_uses_correct_one_based_station_indices_and_one_request(monkeypatch):
    await setup_mocks(monkeypatch, [station(1, 0.2), station(2, 0.5), station(3, 0.8)])
    calls = []

    async def unique_table(coordinates, sources, destinations):
        calls.append((coordinates, sources, destinations))
        distances = (
            (101, 102, 103, 541),
            (0, 12, 13, 401),
            (21, 0, 23, 402),
            (31, 32, 0, 403),
        )
        durations = (
            (1001, 1002, 1003, 30000),
            (0, 112, 113, 2001),
            (121, 0, 123, 2002),
            (131, 132, 0, 2003),
        )
        return RouteTableResult(
            distances_km=distances,
            durations_seconds=durations,
            sources=tuple(RouteTableWaypoint(tuple(coordinates[index]), 0) for index in sources),
            destinations=tuple(
                RouteTableWaypoint(tuple(coordinates[index]), 0) for index in destinations
            ),
        )

    monkeypatch.setattr(trip_planning, "get_route_table", unique_table)
    captured = {}

    def fake_planner(**kwargs):
        captured.update(kwargs)
        return plan_fuel_stops(**kwargs)

    monkeypatch.setattr(trip_planning, "plan_fuel_stops", fake_planner)
    await trip_planning.plan_trip(request())

    assert len(calls) == 1
    coordinates, sources, destinations = calls[0]
    assert sources == [0, 1, 2, 3]
    assert destinations == [1, 2, 3, 4]
    assert coordinates[0] == tuple(ROUTE["waypoints"][0]["location"])
    assert coordinates[-1] == tuple(ROUTE["waypoints"][1]["location"])
    candidates = captured["station_candidates"]
    assert [candidate.origin_to_station_driving_distance_km for candidate in candidates] == [
        101, 102, 103
    ]
    assert [candidate.station_to_destination_driving_distance_km for candidate in candidates] == [
        401, 402, 403
    ]
    assert [candidate.detour_distance_km for candidate in candidates] == [-39, -37, -35]
    assert [candidate.detour_duration_seconds for candidate in candidates] == [
        1001 + 2001 - 30000,
        1002 + 2002 - 30000,
        1003 + 2003 - 30000,
    ]
    assert captured["station_to_station_distances_km"] == {
        ("node/1", "node/2"): 12,
        ("node/1", "node/3"): 13,
        ("node/2", "node/3"): 23,
    }


@pytest.mark.asyncio
async def test_missing_original_waypoints_uses_resolved_location_coordinates(monkeypatch):
    route_without_waypoints = {key: value for key, value in ROUTE.items() if key != "waypoints"}
    captured = {}

    async def inspect_table(coordinates, sources, destinations):
        captured.update({"coordinates": coordinates, "sources": sources, "destinations": destinations})
        return table_for_request(coordinates, sources, destinations)

    await setup_mocks(monkeypatch, [station(1, 0.5)], inspect_table)
    monkeypatch.setattr(
        trip_planning, "get_route", lambda *_: _return(route_without_waypoints)
    )
    await trip_planning.plan_trip(request())
    assert captured["coordinates"][0] == (72.8777, 19.076)
    assert captured["coordinates"][-1] == (73.8278, 15.4909)


@pytest.mark.asyncio
async def test_conflicting_records_are_excluded_before_measurement(monkeypatch):
    first = station(1, 0.2)
    cafe = categorized_place(2, 0.4, "cafe")
    await setup_mocks(monkeypatch, [first, cafe, station(1, 0.3), cafe])
    result = await trip_planning.plan_trip(request())
    assert result.places == (cafe,)
    assert not result.evaluated_station_ids
    assert any("conflicting OSM" in warning for warning in result.warnings)


@pytest.mark.asyncio
async def test_mutated_tags_remove_only_affected_visit(monkeypatch):
    cafe = categorized_place(2, 0.4, "cafe")
    await setup_mocks(monkeypatch, [station(1, 0.2), cafe])
    original = trip_planning.build_measured_itinerary

    def mutate(*args):
        cafe.tags["cuisine"] = "invented"
        return original(*args)

    monkeypatch.setattr(trip_planning, "build_measured_itinerary", mutate)
    trip = request()
    trip.vehicle.current_fuel_l = 25
    result = await trip_planning.plan_trip(trip)
    assert result.fuel_plan.status == "complete"
    assert result.itinerary_status == "unavailable"
    assert result.validation_status == "repaired"
    assert not result.itinerary.stops


@pytest.mark.asyncio
async def test_failed_fuel_recovery_preserves_repaired_visits(monkeypatch):
    first = station(1, 0.2)
    await setup_mocks(monkeypatch, [first, categorized_place(2, 0.4, "cafe")])
    original = trip_planning.build_measured_itinerary

    def duplicate(*args):
        itinerary, count = original(*args)
        itinerary.stops *= 2
        return itinerary, count

    def mutate(**kwargs):
        first.tags["fuel:petrol"] = "yes"
        return plan_fuel_stops(**kwargs)

    monkeypatch.setattr(trip_planning, "build_measured_itinerary", duplicate)
    monkeypatch.setattr(trip_planning, "plan_fuel_stops", mutate)
    trip = request()
    trip.vehicle.current_fuel_l = 25
    result = await trip_planning.plan_trip(trip)
    assert result.fuel_plan.status == "unavailable"
    assert not result.fuel_plan.recommendations
    assert result.validation_status == "invalid"
    assert result.itinerary_status == "selected"
    assert [stop.stop_id for stop in result.itinerary.stops] == ["node/2"]


@pytest.mark.asyncio
async def test_detour_threshold_is_distinct_from_rejected_selection(monkeypatch):
    await setup_mocks(monkeypatch, [categorized_place(1, 0.4, "cafe")])
    trip = request()
    trip.preferences.max_detour_minutes = 1
    result = await trip_planning.plan_trip(trip)
    assert result.itinerary_status == "no_eligible_stops"
    assert result.validation_status == "valid"


@pytest.mark.asyncio
@pytest.mark.parametrize("legs,expected", [
    ((100, 250, 295), "verified"), ((100, 250.01, 295), "incomplete"),
    ((100, 250, 851), "incomplete"), ((100, 250), "not_assessed"),
    ((100, 250, None), "not_assessed"),
])
async def test_combined_measurement_orders_visits_and_checks_reserve(monkeypatch, legs, expected):
    cafe, pump = categorized_place(1, 0.2, "cafe"), station(2, 0.5)
    await setup_mocks(monkeypatch, [pump, cafe])
    calls = []

    async def measure(points):
        calls.append(points)
        return measured_route(points, legs)

    monkeypatch.setattr(trip_planning, "get_ordered_route", measure)
    trip = request()
    trip.vehicle.current_fuel_l = 25  # 350 km before reserve, 850 km after refill
    result = await trip_planning.plan_trip(trip)
    assert calls == [[tuple(ROUTE["waypoints"][0]["location"]), (cafe.longitude, cafe.latitude),
                      (pump.longitude, pump.latitude), tuple(ROUTE["waypoints"][1]["location"])]]
    assert result.combined.status == expected
    assert result.fuel_plan.status == "complete" and result.validation_status == "valid"
    assert result.route == ROUTE and result.itinerary.stops[0].stop_id == cafe.stop_id
    if expected == "incomplete":
        assert any("below the fuel reserve" in warning for warning in result.warnings)
        assert result.combined.failed_leg == (("node/1", "node/2") if legs[1] > 250
                                              else ("node/2", "destination"))


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [RoutingUnavailableError, RoutingMalformedResponseError, TimeoutError])
async def test_optional_measurement_outage_keeps_plan(monkeypatch, error):
    await setup_mocks(monkeypatch, [station(1, 0.2), categorized_place(2, 0.4, "cafe")])
    trip = request()
    trip.vehicle.current_fuel_l = 25
    baseline = await trip_planning.plan_trip(trip)

    async def fail(points):
        raise error("private details")

    monkeypatch.setattr(trip_planning, "get_ordered_route", fail)
    result = await trip_planning.plan_trip(trip)
    assert baseline.combined.status == "verified"
    assert result.combined.status == "not_assessed"
    assert result.fuel_plan == baseline.fuel_plan and result.itinerary == baseline.itinerary
    assert result.route == baseline.route and result.fuel_calculation == baseline.fuel_calculation
    assert any("could not be verified" in w for w in result.warnings)
    assert "private details" not in str(result.warnings)


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [asyncio.CancelledError, RuntimeError])
async def test_combined_route_cancellation_and_bugs_propagate(monkeypatch, error):
    await setup_mocks(monkeypatch, [categorized_place(1, 0.4, "cafe")])
    trip = request()
    trip.vehicle.current_fuel_l = 45

    async def fail(points):
        raise error()

    monkeypatch.setattr(trip_planning, "get_ordered_route", fail)
    with pytest.raises(error):
        await trip_planning.plan_trip(trip)


@pytest.mark.asyncio
@pytest.mark.parametrize("fuel,current,with_visits", [
    ("cng", 45, True), ("petrol", 10, True), ("petrol", 45, False),
])
async def test_skip_unnecessary_combined_call(monkeypatch, fuel, current, with_visits):
    await setup_mocks(monkeypatch, [categorized_place(1, 0.4, "cafe")] if with_visits else [])
    trip = request()
    trip.vehicle.current_fuel_l = current
    trip.vehicle.fuel_type = fuel
    monkeypatch.setattr(trip_planning, "get_ordered_route",
                        lambda *_: pytest.fail("Unexpected OSRM combined call"))
    result = await trip_planning.plan_trip(trip)
    assert result.combined.status == "not_assessed"


@pytest.mark.asyncio
async def test_combined_route_deadline_returns_original_plan(monkeypatch):
    await setup_mocks(monkeypatch, [categorized_place(1, 0.3, "cafe")])
    trip = request()
    trip.vehicle.current_fuel_l = 45
    started = asyncio.Event()

    async def stalled(points):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(trip_planning, "get_ordered_route", stalled)
    monkeypatch.setattr(trip_planning, "TIMEOUT_SECONDS", 0.01)
    result = await asyncio.wait_for(trip_planning.plan_trip(trip), timeout=2)
    assert started.is_set() and result.combined.status == "not_assessed"
    assert result.fuel_plan.status == "not_required" and result.itinerary_status == "selected"


@pytest.mark.asyncio
async def test_recovery_replays_each_new_failure_without_replacing_required_station(monkeypatch):
    pump = station(2, 0.4)
    a, b, c = [categorized_place(i, pos, "cafe") for i, pos in [(1, .2), (3, .6), (4, .8)]]
    await setup_mocks(monkeypatch, [pump, c, b, a])
    trip = request()
    trip.vehicle.current_fuel_l = 25
    original = await trip_planning.plan_trip(trip)
    calls = []

    async def measure(points):
        calls.append(points[1:-1])
        # Fail at the pump, then at destination, then meet both reserves exactly.
        legs = [(100, 251, 100, 100, 100), (350, 100, 100, 651), (350, 100, 750)][len(calls) - 1]
        return measured_route(points, legs, 36000 - len(calls) * 600)

    monkeypatch.setattr(trip_planning, "get_ordered_route", measure)
    result = await trip_planning.plan_trip(trip)
    assert calls == [[(p.longitude, p.latitude) for p in stops]
                     for stops in [(a, pump, b, c), (pump, b, c), (pump, c)]]
    assert result.fuel_plan == original.fuel_plan and result.route == original.route
    assert result.combined.status == "verified" and result.validation_status == "repaired"
    assert [(s.stop_id, s.sequence) for s in result.itinerary.stops] == [(c.stop_id, 1)]
    assert result.combined.details.recovery_attempts == 2
    assert result.combined.details.verified_distance_km == 1200
    assert result.combined.details.verified_duration_minutes == 570
    assert result.combined.details.verified_geometry.coordinates[1:-1] == calls[-1]
    assert [s.stop_id for s in result.combined.details.removed_stops] == [a.stop_id, b.stop_id]
    assert not any("below the fuel reserve" in w for w in result.warnings)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["exhausted", "outage", "deadline", "malformed", "cancel", "bug"])
async def test_recovery_bounded_and_provisional_edits_never_leak(monkeypatch, failure):
    visits = [categorized_place(i, i / 6, "cafe") for i in range(1, 6)]
    await setup_mocks(monkeypatch, visits)
    trip = request()
    trip.vehicle.current_fuel_l = 45
    original = await trip_planning.plan_trip(trip)
    counts = []

    async def measure(points):
        counts.append(len(points))
        if len(counts) > 1:
            if failure == "outage":
                raise RoutingUnavailableError("private")
            if failure == "malformed":
                return measured_route(points, (1,))
            if failure == "deadline":
                await asyncio.sleep(1)
                pytest.fail("Deadline ignored")
            if failure == "cancel":
                raise asyncio.CancelledError()
            if failure == "bug":
                raise RuntimeError()
        return measured_route(points, (10,) * (len(points) - 2) + (751,))

    monkeypatch.setattr(trip_planning, "get_ordered_route", measure)
    if failure == "deadline":
        monkeypatch.setattr(trip_planning, "RECOVERY_TIMEOUT_SECONDS", 0.01)
    if failure in ("cancel", "bug"):
        with pytest.raises(asyncio.CancelledError if failure == "cancel" else RuntimeError):
            await trip_planning.plan_trip(trip)
        return
    result = await trip_planning.plan_trip(trip)
    assert counts == ([7, 6, 5] if failure == "exhausted" else [7, 6])
    assert result.itinerary == original.itinerary and result.fuel_plan == original.fuel_plan
    assert result.validation_status == original.validation_status
    assert result.combined.status == "incomplete"
    assert result.combined.failed_leg == ("node/5", "destination")
    assert result.combined.details.recovery_attempts == len(counts) - 1
    assert result.combined.details.verified_geometry is None
    assert result.combined.details.verified_duration_minutes is None
    assert result.combined.details.verified_distance_km is None
    assert result.combined.details.removed_stops == []
    assert any("below the fuel reserve" in w for w in result.warnings)
    assert "private" not in str(result.warnings)


@pytest.mark.asyncio
async def test_exact_reserve_does_not_trigger_recovery(monkeypatch):
    await setup_mocks(monkeypatch, [station(3, .6), categorized_place(1, .2, "cafe"),
                                    categorized_place(2, .4, "cafe")])
    trip = request()
    trip.vehicle.mileage_kmpl = 15
    trip.vehicle.current_fuel_l = 27.5  # 300 km usable
    calls = []

    async def measure(points):
        calls.append(points)
        return measured_route(points, (8, 70, 222, 295))

    monkeypatch.setattr(trip_planning, "get_ordered_route", measure)
    result = await trip_planning.plan_trip(trip)
    assert len(calls) == 1 and result.combined.status == "verified"
    assert result.combined.details.recovery_attempts == 0 and len(result.itinerary.stops) == 2


@pytest.mark.asyncio
async def test_recovery_deadline_is_shared_across_both_attempts(monkeypatch, caplog):
    await setup_mocks(monkeypatch, [categorized_place(i, i / 5, "cafe") for i in range(1, 5)])
    trip = request()
    trip.vehicle.current_fuel_l = 45
    timeout = asyncio.timeout
    budgets = []
    calls = []

    def track(seconds):
        scope = timeout(seconds)
        if seconds == 7:
            budgets.append(scope)
        return scope

    async def measure(points):
        calls.append(points)
        if len(calls) == 3:
            # Expire the original recovery scope during the second trial without wall-clock sleeps.
            assert len(budgets) == 1
            budgets[0].reschedule(asyncio.get_running_loop().time())
            await asyncio.sleep(0)
            pytest.fail("Original recovery deadline ignored")
        return measured_route(points, (10,) * (len(points) - 2) + (751,))

    monkeypatch.setattr(trip_planning, "RECOVERY_TIMEOUT_SECONDS", 7)
    monkeypatch.setattr(asyncio, "timeout", track)
    monkeypatch.setattr(trip_planning, "get_ordered_route", measure)
    with caplog.at_level(logging.INFO, logger=trip_planning.__name__):
        result = await trip_planning.plan_trip(trip)
    assert len(calls) == 3 and len(result.itinerary.stops) == 4
    assert result.combined.status == "incomplete" and not result.combined.details.removed_stops
    assert "combined_recovery=deadline_exceeded" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["snap", "geometry", "duration", "initial_excursion"])
async def test_invalid_ordered_route_preserves_original_visits(monkeypatch, caplog, failure):
    from app import routing

    await setup_mocks(monkeypatch, [categorized_place(i, i / 4, "cafe") for i in range(1, 4)])
    trip = request()
    trip.vehicle.current_fuel_l = 45
    calls = []
    transport = httpx.MockTransport

    def respond(request):
        points = [list(map(float, pair.split(","))) for pair in request.url.path.split("/")[-1].split(";")]
        calls.append(points)
        waypoints = [dict(location=p, distance=0) for p in points]
        legs = [dict(distance=routing._GEOD.inv(*a, *b)[2], duration=100)
                for a, b in zip(points, points[1:])]
        duration = 100 * len(legs)
        geometry = dict(type="LineString", coordinates=points)
        if failure == "initial_excursion":
            geometry["coordinates"] = [points[0], [0, 0], *points[1:]]
        elif len(calls) == 1:
            # A measured out-and-back loop pushes the last leg beyond reserve.
            turn = routing._GEOD.fwd(*points[-2], 90, 300000)[:2]
            geometry["coordinates"] = [*points[:-1], turn, *points[-2:]]
            legs[-1]["distance"] += 600000
        elif failure == "snap":
            waypoints[1].update(distance=220)
        elif failure == "geometry":
            geometry["coordinates"] = [points[0], points[-1]]
        else:
            duration += 100
        return httpx.Response(200, json=dict(code="Ok", waypoints=waypoints, routes=[
            dict(distance=sum(leg["distance"] for leg in legs), duration=duration, legs=legs,
                 geometry=geometry)]))

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=transport(respond), **kw))
    monkeypatch.setattr(trip_planning, "get_ordered_route", routing.get_ordered_route)
    with caplog.at_level(logging.INFO, logger=trip_planning.__name__):
        result = await trip_planning.plan_trip(trip)
    if failure == "initial_excursion":
        assert len(calls) == 1 and len(result.itinerary.stops) == 3
        assert result.route == ROUTE and result.combined.status == "not_assessed"
        assert result.combined.details is None and result.fuel_plan.status == "not_required"
        return
    assert len(calls) == 2 and len(result.itinerary.stops) == 3
    assert result.route == ROUTE
    assert result.combined.status == "incomplete"
    assert result.combined.details.verified_distance_km is None
    assert result.combined.details.verified_geometry is None
    assert result.combined.details.verified_duration_minutes is None
    assert not result.combined.details.removed_stops
    assert "combined_recovery=measurement_unavailable" in caplog.text


@pytest.mark.asyncio
async def test_missing_visit_snaps_keep_fuel_and_skip_ordered_request(monkeypatch):
    from dataclasses import replace

    pump = station(1, .2)
    visits = [categorized_place(i, i / 5, "cafe") for i in (2, 3)]
    await setup_mocks(monkeypatch, [pump, *visits])
    trip = request()
    trip.vehicle.current_fuel_l = 25
    baseline = await trip_planning.plan_trip(trip)

    async def table(coordinates, sources, destinations):
        result = table_for_request(coordinates, sources, destinations)
        if len(sources) == 2:
            return result
        return replace(result, sources=tuple(
            replace(p, snap_distance_m=None) if i else p for i, p in enumerate(result.sources)
        ))

    monkeypatch.setattr(trip_planning, "get_route_table", table)
    monkeypatch.setattr(trip_planning, "get_ordered_route",
                        lambda *_: pytest.fail("No unverified visits may reach ordered replay"))
    result = await trip_planning.plan_trip(trip)
    assert baseline.fuel_plan.status == "complete" and result.fuel_plan == baseline.fuel_plan
    assert result.places == baseline.places and not result.itinerary.stops
    assert result.itinerary_status == "unavailable" and result.combined.status == "not_assessed"
    assert any("Skipped 2" in warning for warning in result.warnings)
