"""Orchestration for route discovery and deterministic fuel-stop planning."""

import asyncio
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from itertools import pairwise
import logging
import math
from types import MappingProxyType
from time import perf_counter

from app.combined_route import CombinedAssessment, assess_combined_route, ordered_stops, recovery_candidate
from app.fuel import (
    SUPPORTED_FUEL_TYPES,
    UNSUPPORTED_FUEL_WARNING,
    FuelResult,
    FuelStationCandidate,
    SequentialFuelPlan,
    calculate_fuel,
    classify_fuel_compatibility,
    plan_fuel_stops,
)
from app.itinerary import (
    MAX_ITINERARY_SHORTLIST,
    attach_table_detours,
    build_itinerary_shortlist,
    build_measured_itinerary,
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
from app.plan_validation import PlanningEvidence, capture_identity, checked_visits, distinct_places, validate_plan
from app.performance import measure_stage
from app.places import OSMPlace, OverpassUnavailableError
from app.routing import (
    RoutingMalformedResponseError,
    RoutingError,
    calculate_detour_distance,
    calculate_detour_duration,
    TIMEOUT_SECONDS,
    get_ordered_route,
    get_route,
    get_route_table,
    resolve_location,
)
from app.schemas import (
    MAX_RECOVERY_ATTEMPTS, ItineraryResult, ItineraryStatus, PlacesDiscoveryStatus,
    PlanValidationStatus, RemovedVisit, TripPlanRequest,
)


MAX_FUEL_STATION_CANDIDATES = 10
RECOVERY_TIMEOUT_SECONDS = 10.0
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
    itinerary: ItineraryResult = field(default_factory=ItineraryResult)
    validation_status: PlanValidationStatus = "invalid"
    itinerary_status: ItineraryStatus = "unavailable"
    combined: CombinedAssessment = CombinedAssessment("not_assessed")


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
    places: list[OSMPlace], projected_route, limit: int = MAX_FUEL_STATION_CANDIDATES,
    *, fuel_type: str = "petrol",
) -> list[tuple[OSMPlace, float]]:
    """Return distinct fuel stations sampled across route progress."""
    by_id: dict[str, tuple[OSMPlace, float]] = {}
    confirmed = set()
    fuel_candidate_count = sum(place.category == "fuel" for place in places)
    processed_count = 0
    started = perf_counter()
    try:
        for place in places:
            if place.category != "fuel" or place.stop_id in by_id:
                continue
            compatibility = classify_fuel_compatibility(place.tags, fuel_type)
            if compatibility == "incompatible":
                continue
            if compatibility == "compatible":
                confirmed.add(place.stop_id)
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
    # Keep the original evenly spaced targets. Prefer a confirmed station
    # within each target's region without losing coverage elsewhere.
    indices = [round(i * (len(ordered) - 1) / (limit - 1)) for i in range(limit)]
    edges = [0] + [(a + b) // 2 + 1 for a, b in zip(indices, indices[1:])] + [len(ordered)]
    selected = []
    for target, start, end in zip(indices, edges, edges[1:]):
        index = min(range(start, end), key=lambda i: (
            ordered[i][0].stop_id not in confirmed, abs(i - target), i,
        ))
        selected.append(ordered[index])
    return selected


def select_places_for_response(
    places: tuple[OSMPlace, ...] | list[OSMPlace],
    geometry: dict,
    limit: int = 100,
) -> list[OSMPlace]:
    """Select a fair category mix, sampling each category across route progress."""
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        raise ValueError("limit must be a positive integer")

    eligible_categories = {
        "fuel", "restaurant", "cafe", "viewpoint",
        "historical_attraction", "natural_attraction", "tourist_attraction",
    }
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
    categories = sorted(eligible_categories.intersection(
        place.category for _, _, place in positions
    ))
    by_category: dict[str, list[tuple[float, str, OSMPlace]]] = {
        category: [] for category in categories
    }
    for item in positions:
        by_category[item[2].category].append(item)

    with measure_stage("response_selection_sort"):
        for category in categories:
            by_category[category].sort(key=lambda item: (item[0], item[1]))

    # Progressive round-robin allocation gives each available category an
    # equal share. Retain every fuel record when that still leaves room for
    # one representative from every other available category. Exhausted
    # categories leave the next slots to the others.
    allocations = {category: 0 for category in categories}
    selected_count = 0
    if "fuel" in by_category:
        other_categories = [category for category in categories if category != "fuel"]
        fuel_count = len(by_category["fuel"])
        if fuel_count + len(other_categories) <= limit:
            allocations["fuel"] = fuel_count
            selected_count = fuel_count
            for category in other_categories:
                allocations[category] = 1
            selected_count += len(other_categories)

    while selected_count < limit:
        allocated_in_round = False
        for category in categories:
            if selected_count >= limit:
                break
            if allocations[category] < len(by_category[category]):
                allocations[category] += 1
                selected_count += 1
                allocated_in_round = True
        if not allocated_in_round:
            break

    selected: list[tuple[float, str, OSMPlace]] = []
    for category in categories:
        ordered = by_category[category]
        allocation = allocations[category]
        if allocation == len(ordered):
            selected.extend(ordered)
        elif allocation == 1:
            selected.append(ordered[0])
        elif allocation > 1:
            indices = [round(index * (len(ordered) - 1) / (allocation - 1))
                       for index in range(allocation)]
            selected.extend(ordered[index] for index in indices)

    selected.sort(key=lambda item: (item[0], item[1]))
    return [place for _, _, place in selected]


async def plan_trip(request: TripPlanRequest) -> TripPlanningResult:
    """Run the workflow and emit a total latency/request-count summary."""
    started = perf_counter()
    request_counts = {
        "original_route": 0,
        "route_table": 0,
        "combined_route": 0,
    }
    try:
        return await _run_trip_planning(request, request_counts)
    finally:
        logger.info(
            "trip_planning total_duration_seconds=%.6f "
            "osrm_requests_original_route=%d "
            "osrm_requests_route_table=%d osrm_requests_combined_route=%d",
            perf_counter() - started,
            request_counts["original_route"],
            request_counts["route_table"],
            request_counts["combined_route"],
        )


async def _measure_combined_route(
    request: TripPlanRequest, itinerary: ItineraryResult, fuel: SequentialFuelPlan,
    validation: PlanValidationStatus, origin: tuple[float, float], destination: tuple[float, float],
    request_counts: dict[str, int],
) -> CombinedAssessment:
    """Measure one exact stop sequence without reusing distances from other routes."""
    if fuel.status == "unsupported":
        return CombinedAssessment("not_assessed", "unsupported")
    if validation not in ("valid", "repaired") or fuel.status not in ("complete", "not_required"):
        return CombinedAssessment("not_assessed", "invalid_plan")
    if not itinerary.stops:
        return CombinedAssessment("not_assessed", "no_visits")

    try:
        order = ordered_stops(itinerary, fuel)
    except ValueError:
        return CombinedAssessment("not_assessed", "invalid_plan")
    points = {stop.stop_id: (stop.longitude, stop.latitude) for stop in itinerary.stops}
    points.update({rec.station.stop_id: (rec.station.longitude, rec.station.latitude)
                   for rec in fuel.recommendations if rec.stop_kind == "required"})
    coordinates = [origin, *(points[key] for key in order[1:-1]), destination]
    request_counts["combined_route"] += 1
    with _timed_stage("combined_route", osrm_requests=1, legs=len(order) - 1,
                      attempt=request_counts["combined_route"]) as metrics:
        try:
            async with asyncio.timeout(TIMEOUT_SECONDS):
                measured = await get_ordered_route(coordinates)
        except (RoutingError, TimeoutError) as exc:
            metrics.update(error_type=type(exc).__name__, status="not_assessed")
            return CombinedAssessment("not_assessed", "missing_measurement")
        distances = measured.distances_km
        if len(distances) != len(order) - 1:
            metrics["status"] = "not_assessed"
            return CombinedAssessment("not_assessed", "missing_measurement")
        legs = dict(zip(pairwise(order), distances, strict=True))
        assessment = assess_combined_route(request, itinerary, fuel, validation, legs)
        if assessment.status == "verified":
            assert assessment.details is not None
            assessment = replace(assessment, details=assessment.details.model_copy(update={
                "verified_geometry": measured.geometry,
                "verified_duration_minutes": measured.duration_seconds / 60,
            }))
        metrics["status"] = assessment.status
        return assessment


async def _recover_combined_route(
    evidence: PlanningEvidence, itinerary: ItineraryResult, fuel: SequentialFuelPlan,
    assessment: CombinedAssessment, origin: tuple[float, float], destination: tuple[float, float],
    request_counts: dict[str, int],
) -> tuple[ItineraryResult, CombinedAssessment] | None:
    """Keep cumulative edits private until a full measured replay succeeds."""
    def record(outcome: str) -> None:
        logger.info("trip_planning combined_recovery=%s", outcome)

    budget = asyncio.timeout(RECOVERY_TIMEOUT_SECONDS)
    try:
        async with budget:
            for _ in range(MAX_RECOVERY_ATTEMPTS):
                if assessment.reason != "reserve_violation" or not assessment.failed_leg:
                    record("invalid_assessment")
                    return None
                candidate = recovery_candidate(itinerary, fuel, assessment.failed_leg)
                if candidate is None:
                    record("no_eligible_visit")
                    return None
                if checked_visits(evidence, candidate) != candidate:
                    record("invalid_candidate")
                    return None
                assessment = await _measure_combined_route(
                    evidence.request, candidate, fuel, "repaired", origin, destination, request_counts,
                )
                if assessment.status == "verified":
                    record("recovered")
                    return candidate, assessment
                if assessment.status == "not_assessed":
                    record("measurement_unavailable")
                    return None
                itinerary = candidate
            record("attempts_exhausted")
    except TimeoutError:
        if not budget.expired():
            raise
        record("deadline_exceeded")
    return None


async def _run_trip_planning(
    request: TripPlanRequest,
    request_counts: dict[str, int],
) -> TripPlanningResult:
    """Discover route candidates, measure bounded OSRM legs, and plan fuel stops.

    Up to ten stations are measured, retaining all available directed forward pairs.
    """
    with _timed_stage("original_route_retrieval", osrm_requests=1), measure_stage("original_route_retrieval"):
        request_counts["original_route"] += 1
        route = await get_route(request.origin, request.destination)
    vehicle = request.vehicle
    with measure_stage("fuel_planner_execution"):
        fuel_calculation = calculate_fuel(
            distance_km=route["distance_km"],
            mileage_kmpl=vehicle.mileage_kmpl,
            tank_capacity_l=vehicle.tank_capacity_l,
            current_fuel_l=vehicle.current_fuel_l,
            reserve_fraction=request.preferences.reserve_fraction,
        )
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
            logger.warning("Place discovery unavailable: %s", type(exc).__name__)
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
    places, conflicts = distinct_places(places)
    if conflicts:
        discovery_warnings.append(f"Excluded {len(conflicts)} conflicting OSM identities.")
    corridor_places = filter_places_near_route(places, corridor)
    itinerary_candidates = build_itinerary_shortlist(
        corridor_places, geometry, limit=MAX_ITINERARY_SHORTLIST
    )
    fuel_type = vehicle.fuel_type.strip().casefold()
    with measure_stage("fuel_candidate_preparation"):
        selected = []
        if fuel_type in SUPPORTED_FUEL_TYPES:
            selected = _select_distributed_stations(
                corridor_places, projected_route, fuel_type=fuel_type,
            )

    # Freeze identity before handing shortlisted records to either final selector.
    originals = {c.place.stop_id: capture_identity(c.place) for c in itinerary_candidates}
    originals.update({station.stop_id: capture_identity(station) for station, _ in selected})
    measured_itinerary_candidates = []
    itinerary_warnings: list[str] = []
    itinerary = ItineraryResult(
        summary="No non-fuel itinerary stops were selected from available corridor places."
    )
    itinerary_status: ItineraryStatus = "no_candidates" if discovery_status == "available" else "unavailable"
    if itinerary_candidates:
        itinerary_status = "unavailable"
        itinerary_coordinates = [origin]
        itinerary_coordinates.extend(
            (candidate.place.longitude, candidate.place.latitude)
            for candidate in itinerary_candidates
        )
        itinerary_coordinates.append(destination)
        itinerary_count = len(itinerary_candidates)
        itinerary_sources = list(range(itinerary_count + 1))
        itinerary_destinations = list(range(1, itinerary_count + 2))
        try:
            request_counts["route_table"] += 1
            with measure_stage("osrm_table_request"), _timed_stage(
                "itinerary_detour_table_request",
                selected_candidates=itinerary_count,
                osrm_requests=1,
            ):
                itinerary_table = await get_route_table(
                    itinerary_coordinates,
                    itinerary_sources,
                    itinerary_destinations,
                )
            measured_itinerary_candidates, table_warnings = attach_table_detours(
                itinerary_candidates,
                itinerary_table,
                route["distance_km"],
                route["duration_seconds"],
                origin=origin,
                destination=destination,
            )
            itinerary_warnings.extend(table_warnings)
            itinerary, over_limit_count = build_measured_itinerary(
                list(measured_itinerary_candidates),
                request.preferences.max_detour_minutes,
            )
            if measured_itinerary_candidates:
                itinerary_status = "no_eligible_stops"
            if over_limit_count:
                itinerary_warnings.append(
                    f"{over_limit_count} itinerary candidate(s) exceeded the "
                    f"{request.preferences.max_detour_minutes:g}-minute individual detour limit."
                )
        except RoutingError as exc:
            logger.warning("Itinerary detour validation unavailable: %s", type(exc).__name__)
            itinerary = ItineraryResult(
                summary=(
                    "No itinerary stops were detour-validated because the OSRM Table "
                    "request was unavailable."
                )
            )
            itinerary_warnings.append(
                "Itinerary detours could not be validated with OSRM Table."
            )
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
        except RoutingError:
            candidate_warnings.extend(
                f"Could not evaluate fuel station {station.stop_id} because the OSRM Table service was unavailable."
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

    evidence = PlanningEvidence(
        request=request.model_copy(deep=True),
        route=MappingProxyType({"distance_km": route["distance_km"]}),
        originals=MappingProxyType(originals),
        corridor_ids=frozenset(p.stop_id for p in corridor_places),
        fuel=MappingProxyType({c.station.stop_id: c for c in candidates}),
        legs=MappingProxyType(pairwise.copy()),
        visits=MappingProxyType({c.place.stop_id: c for c in measured_itinerary_candidates}),
    )
    with measure_stage("fuel_planner_execution"), _timed_stage("fuel_planner_execution", osrm_requests=0):
        if fuel_type in SUPPORTED_FUEL_TYPES:
            fuel_plan = plan_fuel_stops(
                fuel_type=fuel_type,
                current_fuel_l=vehicle.current_fuel_l,
                tank_capacity_l=vehicle.tank_capacity_l,
                mileage_kmpl=vehicle.mileage_kmpl,
                reserve_fraction=request.preferences.reserve_fraction,
                station_candidates=candidates,
                destination_route_distance_km=route["distance_km"],
                station_to_station_distances_km=pairwise,
            )
        else:
            # The response contract still requires the baseline litre fields below.
            fuel_plan = SequentialFuelPlan((), (UNSUPPORTED_FUEL_WARNING,), "unsupported")
    proposed_visits = bool(itinerary.stops)
    fuel_plan, itinerary, validation_status, issues = validate_plan(evidence, fuel_plan, itinerary)
    if itinerary.stops:
        itinerary_status = "selected"
    elif proposed_visits:
        # A rejected selection is different from a measured shortlist over the detour limit.
        itinerary_status = "unavailable"
    with measure_stage("combined_route_assessment"):
        combined = await _measure_combined_route(
            request, itinerary, fuel_plan, validation_status, origin, destination, request_counts,
        )
        if combined.status == "incomplete":
            original = itinerary
            before = request_counts["combined_route"]
            recovered = await _recover_combined_route(
                evidence, itinerary, fuel_plan, combined, origin, destination, request_counts,
            )
            if recovered is not None:
                itinerary, combined = recovered
                removed = len(original.stops) - len(itinerary.stops)
                visits = "visit" if removed == 1 else "visits"
                validation_status = "repaired"
                issues.append(
                    f"Removed {removed} sightseeing {visits} to preserve the fuel reserve. "
                    "Required fuel stops are unchanged."
                )
            retained = {s.stop_id for s in itinerary.stops}
            removed_stops = [RemovedVisit(stop_id=s.stop_id, name=s.name)
                             for s in original.stops if s.stop_id not in retained]
            assert combined.details is not None  # Both verified and incomplete replays carry assumptions.
            combined = replace(combined, details=combined.details.model_copy(update={
                "recovery_attempts": request_counts["combined_route"] - before,
                "removed_stops": removed_stops,
            }))
    if combined.status == "incomplete":
        issues.append(
            "The route with sightseeing stops would fall below the fuel reserve. "
            "Review the stops and refuelling plan before travelling."
        )
    elif combined.reason == "missing_measurement":
        issues.append("Driving distances with sightseeing stops could not be verified.")
    return TripPlanningResult(
        combined=combined,
        validation_status=validation_status,
        itinerary_status=itinerary_status,
        route=route,
        places=tuple(places),
        fuel_calculation=fuel_calculation,
        fuel_plan=fuel_plan,
        warnings=tuple(
            discovery_warnings + itinerary_warnings + candidate_warnings + pair_warnings + issues
        ),
        evaluated_station_ids=tuple(item[0].stop_id for item in measured),
        places_discovery_status=discovery_status,
        itinerary=itinerary,
    )
