"""Orchestration for route discovery and deterministic fuel-stop planning."""

from dataclasses import dataclass
from contextlib import contextmanager
import logging
import math
from time import perf_counter

from app.fuel import (
    FuelResult,
    FuelStationCandidate,
    SequentialFuelPlan,
    calculate_fuel,
    plan_fuel_stops,
)
from app.geo import (
    batch_route_progress_km,
    create_route_corridor,
    filter_places_near_route,
    geojson_to_linestring,
    project_geometry,
    route_progress_km,
)
from app.place_discovery import LocalPlacesCoverageError, LocalPlacesUnavailableError, discover_places
from app.performance import measure_stage
from app.places import OSMPlace, OverpassUnavailableError
from app.routing import (
    RoutingMalformedResponseError,
    RoutingError,
    calculate_detour_distance,
    calculate_detour_duration,
    get_route,
    get_route_table,
    resolve_location,
)
from app.schemas import PlacesDiscoveryStatus, TripPlanRequest


MAX_FUEL_STATION_CANDIDATES = 10
logger = logging.getLogger(__name__)


@contextmanager
def _timed_stage(stage: str, **attributes):
    """Log elapsed time for one orchestration stage, including failures."""
    started = perf_counter()
    try:
        yield attributes
    finally:
        details = " ".join(f"{key}={value}" for key, value in attributes.items())
        suffix = f" {details}" if details else ""
        logger.info(
            "trip_planning stage=%s duration_seconds=%.6f%s",
            stage,
            perf_counter() - started,
            suffix,
        )


@dataclass(frozen=True)
class TripPlanningResult:
    """Data assembled for a later API response-model mapping."""

    route: dict
    places: tuple[OSMPlace, ...]
    fuel_calculation: FuelResult
    fuel_plan: SequentialFuelPlan
    warnings: tuple[str, ...]
    evaluated_station_ids: tuple[str, ...]
    places_discovery_status: PlacesDiscoveryStatus = "available"


def _coordinate_from_waypoint(route: dict, index: int) -> tuple[float, float] | None:
    """Read and validate a snapped OSRM waypoint location when supplied."""
    waypoints = route.get("waypoints")
    if waypoints is None:
        return None
    if not isinstance(waypoints, list) or len(waypoints) != 2:
        raise RoutingMalformedResponseError(
            "OSRM returned malformed origin or destination waypoint data."
        )
    waypoint = waypoints[index]
    if not isinstance(waypoint, dict):
        raise RoutingMalformedResponseError("OSRM waypoint must be an object.")
    location = waypoint.get("location")
    if not isinstance(location, (list, tuple)) or len(location) != 2:
        raise RoutingMalformedResponseError("OSRM waypoint location is malformed.")
    longitude, latitude = location
    for value in (longitude, latitude):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise RoutingMalformedResponseError("OSRM waypoint location is malformed.")
        try:
            if not math.isfinite(float(value)):
                raise RoutingMalformedResponseError("OSRM waypoint location is malformed.")
        except (OverflowError, ValueError) as exc:
            raise RoutingMalformedResponseError(
                "OSRM waypoint location is malformed."
            ) from exc
    if not -180 <= longitude <= 180 or not -90 <= latitude <= 90:
        raise RoutingMalformedResponseError("OSRM waypoint location is out of range.")
    return float(longitude), float(latitude)


def _select_distributed_stations(
    places: list[OSMPlace], projected_route, limit: int = MAX_FUEL_STATION_CANDIDATES
) -> list[tuple[OSMPlace, float]]:
    """Return distinct fuel stations sampled across route progress."""
    by_id: dict[str, tuple[OSMPlace, float]] = {}
    fuel_candidate_count = sum(place.category == "fuel" for place in places)
    processed_count = 0
    started = perf_counter()
    try:
        for place in places:
            if place.category != "fuel" or place.stop_id in by_id:
                continue
            processed_count += 1
            by_id[place.stop_id] = (place, route_progress_km(projected_route, place))
    finally:
        logger.info(
            "trip_planning stage=route_progress_calculation duration_seconds=%.6f "
            "input_fuel_candidates=%d fuel_candidates_processed=%d "
            "route_progress_values=%d",
            perf_counter() - started,
            fuel_candidate_count,
            processed_count,
            len(by_id),
        )

    ordered = sorted(by_id.values(), key=lambda item: (item[1], item[0].stop_id))
    if len(ordered) <= limit:
        return ordered
    # Evenly spaced indices include both route ends and cap the result at limit.
    indices = [round(i * (len(ordered) - 1) / (limit - 1)) for i in range(limit)]
    return [ordered[index] for index in indices]


def select_places_for_response(
    places: tuple[OSMPlace, ...] | list[OSMPlace],
    geometry: dict,
    limit: int = 100,
) -> list[OSMPlace]:
    """Choose distinct eligible places evenly across route progress when needed."""
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        raise ValueError("limit must be a positive integer")

    eligible_categories = {"fuel", "restaurant", "cafe", "viewpoint"}
    distinct: list[OSMPlace] = []
    seen_ids: set[str] = set()
    for place in places:
        if place.category not in eligible_categories or place.stop_id in seen_ids:
            continue
        seen_ids.add(place.stop_id)
        distinct.append(place)

    if len(distinct) <= limit:
        return distinct

    progress = batch_route_progress_km(geometry, distinct)
    positions = [(distance, place.stop_id, place) for distance, place in zip(progress, distinct)]
    with measure_stage("response_selection_sort"):
        ordered = sorted(positions, key=lambda item: (item[0], item[1]))
    if limit == 1:
        return [ordered[0][2]]
    indices = [round(index * (len(ordered) - 1) / (limit - 1)) for index in range(limit)]
    return [ordered[index][2] for index in indices]


async def plan_trip(request: TripPlanRequest) -> TripPlanningResult:
    """Run the workflow and emit a total latency/request-count summary."""
    started = perf_counter()
    request_counts = {
        "original_route": 0,
        "route_table": 0,
    }
    try:
        return await _run_trip_planning(request, request_counts)
    finally:
        logger.info(
            "trip_planning total_duration_seconds=%.6f "
            "osrm_requests_original_route=%d "
            "osrm_requests_route_table=%d",
            perf_counter() - started,
            request_counts["original_route"],
            request_counts["route_table"],
        )


async def _run_trip_planning(
    request: TripPlanRequest,
    request_counts: dict[str, int],
) -> TripPlanningResult:
    """Discover route candidates, measure bounded OSRM legs, and plan fuel stops.

    Candidate evaluation is capped at ten stations. Pairwise OSRM measurements
    are limited to adjacent selected stations (at most nine); if planning needs
    a non-adjacent pair, the pure planner reports that missing measurement.
    """
    with _timed_stage("original_route_retrieval", osrm_requests=1), measure_stage("original_route_retrieval"):
        request_counts["original_route"] += 1
        route = await get_route(request.origin, request.destination)
    geometry = route["geometry"]
    origin = _coordinate_from_waypoint(route, 0)
    destination = _coordinate_from_waypoint(route, 1)
    if origin is None:
        origin = resolve_location(request.origin)
    if destination is None:
        destination = resolve_location(request.destination)

    discovery_status: PlacesDiscoveryStatus = "available"
    discovery_warnings: list[str] = []
    with _timed_stage(
        "places_discovery",
        osrm_requests=0,
        input_route_coordinates=len(geometry["coordinates"]),
    ) as stage_counts:
        try:
            places = await discover_places(geometry)
        except (LocalPlacesUnavailableError, OverpassUnavailableError) as exc:
            logger.warning("Place discovery unavailable: %s", exc)
            places = []
            discovery_status = "unavailable"
            discovery_warnings.append(
                "Place discovery is unavailable. Fuel-stop recommendations cannot be "
                "established from mapped stations. Verify fuel availability before travelling."
            )
            if isinstance(exc, LocalPlacesCoverageError):
                discovery_warnings.append(str(exc))
        stage_counts["discovered_places"] = len(places)
    coordinates = geometry["coordinates"]
    with _timed_stage(
        "geojson_to_linestring",
        input_coordinates=len(coordinates),
        output_geometries=1,
    ):
        route_line = geojson_to_linestring(geometry)
    with _timed_stage(
        "route_projection",
        input_coordinates=len(route_line.coords),
        output_coordinates=len(route_line.coords),
    ):
        projected_route = project_geometry(route_line)
    with _timed_stage(
        "corridor_creation",
        input_route_coordinates=len(projected_route.coords),
        output_corridors=1,
    ):
        corridor = create_route_corridor(projected_route)
    corridor_places = filter_places_near_route(places, corridor)
    with measure_stage("fuel_candidate_preparation"):
        selected = _select_distributed_stations(corridor_places, projected_route)

    measured: list[tuple[OSMPlace, float, int, float, float, float, float]] = []
    candidate_warnings: list[str] = []
    table = None
    if selected:
        coordinates = [origin]
        coordinates.extend(
            (station.longitude, station.latitude) for station, _ in selected
        )
        coordinates.append(destination)
        source_indices = list(range(len(selected) + 1))
        destination_indices = list(range(1, len(selected) + 2))
        try:
            request_counts["route_table"] += 1
            with measure_stage("osrm_table_request"), _timed_stage(
                "fuel_station_table_request",
                selected_candidates=len(selected),
                osrm_requests=1,
            ):
                table = await get_route_table(
                    coordinates,
                    source_indices,
                    destination_indices,
                )
        except RoutingError as exc:
            candidate_warnings.extend(
                f"Could not evaluate fuel station {station.stop_id} using OSRM Table: {exc}"
                for station, _ in selected
            )

    with measure_stage("fuel_candidate_preparation"), _timed_stage(
        "fuel_station_matrix_evaluations",
        selected_candidates=len(selected),
        osrm_requests=0,
    ):
        if table is not None:
            for station_index, (station, progress_km) in enumerate(selected, start=1):
                # The API matrix has source rows [origin, stations...] and
                # destination columns [stations..., destination].
                origin_distance = table.distances_km[0][station_index - 1]
                origin_duration = table.durations_seconds[0][station_index - 1]
                destination_distance = table.distances_km[station_index][len(selected)]
                destination_duration = table.durations_seconds[station_index][len(selected)]
                cells = (
                    origin_distance,
                    origin_duration,
                    destination_distance,
                    destination_duration,
                )
                if any(value is None for value in cells):
                    candidate_warnings.append(
                        "Could not evaluate fuel station "
                        f"{station.stop_id}: OSRM Table has a null origin/station/destination cell."
                    )
                    continue
                measured.append((
                    station,
                    progress_km,
                    station_index,
                    origin_distance,
                    origin_duration,
                    destination_distance,
                    destination_duration,
                ))

    candidates = []
    with measure_stage("fuel_candidate_preparation"), _timed_stage("fuel_candidate_construction", osrm_requests=0):
        for (
            station,
            progress_km,
            _,
            origin_distance,
            origin_duration,
            destination_distance,
            destination_duration,
        ) in measured:
            candidates.append(FuelStationCandidate(
                station=station,
                route_progress_km=progress_km,
                origin_to_station_driving_distance_km=origin_distance,
                station_to_destination_driving_distance_km=destination_distance,
                detour_distance_km=calculate_detour_distance(
                    origin_distance + destination_distance,
                    route["distance_km"],
                ),
                detour_duration_seconds=calculate_detour_duration(
                    origin_duration + destination_duration,
                    route["duration_seconds"],
                ),
                corridor_eligible=True,
            ))

    pairwise: dict[tuple[str, str], float] = {}
    pair_warnings: list[str] = []
    with measure_stage("fuel_candidate_preparation"), _timed_stage("station_to_station_matrix_mapping", osrm_requests=0):
        if table is not None:
            for earlier, later in zip(measured, measured[1:]):
                earlier_station, _, earlier_index, *_ = earlier
                later_station, _, later_index, *_ = later
                distance = table.distances_km[earlier_index][later_index - 1]
                if distance is None:
                    pair_warnings.append(
                        "Could not measure OSRM distance between selected stations "
                        f"{earlier_station.stop_id} and {later_station.stop_id}: "
                        "the Table cell is null."
                    )

            # Include every measured forward pair, not only adjacent pairs, so
            # the planner can continue after an unreachable intermediate stop.
            for earlier in measured:
                earlier_station, _, earlier_index, *_ = earlier
                for later in measured:
                    later_station, _, later_index, *_ = later
                    if later_index <= earlier_index:
                        continue
                    distance = table.distances_km[earlier_index][later_index - 1]
                    if distance is None:
                        continue
                    pairwise[(earlier_station.stop_id, later_station.stop_id)] = distance

    vehicle = request.vehicle
    with measure_stage("fuel_planner_execution"), _timed_stage("fuel_planner_execution", osrm_requests=0):
        fuel_plan = plan_fuel_stops(
            current_fuel_l=vehicle.current_fuel_l,
            tank_capacity_l=vehicle.tank_capacity_l,
            mileage_kmpl=vehicle.mileage_kmpl,
            reserve_fraction=request.preferences.reserve_fraction,
            station_candidates=candidates,
            destination_route_distance_km=route["distance_km"],
            station_to_station_distances_km=pairwise,
        )
    with measure_stage("fuel_planner_execution"):
        fuel_calculation = calculate_fuel(
            distance_km=route["distance_km"],
            mileage_kmpl=vehicle.mileage_kmpl,
            tank_capacity_l=vehicle.tank_capacity_l,
            current_fuel_l=vehicle.current_fuel_l,
            reserve_fraction=request.preferences.reserve_fraction,
        )
    return TripPlanningResult(
        route=route,
        places=tuple(places),
        fuel_calculation=fuel_calculation,
        fuel_plan=fuel_plan,
        warnings=tuple(discovery_warnings + candidate_warnings + pair_warnings),
        evaluated_station_ids=tuple(item[0].stop_id for item in measured),
        places_discovery_status=discovery_status,
    )
