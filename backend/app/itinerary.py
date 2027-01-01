"""Deterministic itinerary candidate selection and measured detours."""

from dataclasses import dataclass
import math
from typing import Sequence

from app.geo import batch_route_progress_km
from app.places import OSMPlace
from app.routing import (
    RouteTableResult, calculate_detour_distance, calculate_detour_duration, trusted_road_snap,
)
from app.schemas import ItineraryResult, ItineraryStop

MAX_NON_FUEL_ITINERARY_STOPS = 5
MAX_ITINERARY_SHORTLIST = 20
NON_FUEL_CATEGORIES = (
    "restaurant", "cafe", "viewpoint", "historical_attraction",
    "natural_attraction", "tourist_attraction",
)
ITINERARY_METADATA_VALUE_LIMITS = {
    "cuisine": 100,
    "historic": 100,
    "tourism": 100,
    "leisure": 100,
    "natural": 100,
    "description": 240,
}


@dataclass(frozen=True)
class ItineraryCandidate:
    place: OSMPlace
    route_progress_km: float
    detour_distance_km: float | None = None
    detour_duration_seconds: float | None = None


def _selected_place_metadata(tags: dict[str, str]) -> dict[str, str]:
    """Copy a bounded, explicit whitelist of descriptive OSM tags."""
    metadata: dict[str, str] = {}
    for key, max_length in ITINERARY_METADATA_VALUE_LIMITS.items():
        value = tags.get(key)
        if not isinstance(value, str):
            continue
        cleaned = value.strip()
        if cleaned:
            metadata[key] = cleaned[:max_length].rstrip()
    return metadata


def _validate_limit(limit: int, maximum: int, name: str) -> None:
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
        raise ValueError(f"{name} must be a non-negative integer")
    if limit > maximum:
        raise ValueError(f"{name} cannot exceed {maximum}")


def _deduplicated_candidates(
    places: Sequence[OSMPlace], geometry: dict
) -> list[ItineraryCandidate]:
    distinct: list[OSMPlace] = []
    seen_ids: set[str] = set()
    for place in places:
        if place.category not in NON_FUEL_CATEGORIES or place.stop_id in seen_ids:
            continue
        seen_ids.add(place.stop_id)
        distinct.append(place)

    progress_values = batch_route_progress_km(geometry, distinct)
    candidates = [
        ItineraryCandidate(place, progress)
        for place, progress in zip(distinct, progress_values)
    ]
    return sorted(candidates, key=lambda item: (item.route_progress_km, item.place.stop_id))


def _select_balanced(
    candidates: Sequence[ItineraryCandidate], limit: int
) -> list[ItineraryCandidate]:
    """Round-robin categories, sampling each category across route progress.

    Category order is by median route progress, with category name as the
    deterministic tie-breaker. For a one-slot allocation, the category's
    middle candidate is chosen; for larger allocations, evenly spaced indices
    include the category's route-progress ends.
    """
    if limit == 0 or not candidates:
        return []

    by_category: dict[str, list[ItineraryCandidate]] = {}
    for candidate in candidates:
        by_category.setdefault(candidate.place.category, []).append(candidate)
    for category_candidates in by_category.values():
        category_candidates.sort(
            key=lambda item: (item.route_progress_km, item.place.stop_id)
        )

    categories = sorted(
        by_category,
        key=lambda category: (
            by_category[category][len(by_category[category]) // 2].route_progress_km,
            category,
        ),
    )
    allocations = {category: 0 for category in categories}
    selected_count = 0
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

    selected: list[ItineraryCandidate] = []
    for category in categories:
        category_candidates = by_category[category]
        allocation = allocations[category]
        if allocation == len(category_candidates):
            selected.extend(category_candidates)
        elif allocation == 1:
            selected.append(category_candidates[len(category_candidates) // 2])
        elif allocation > 1:
            indices = [
                round(index * (len(category_candidates) - 1) / (allocation - 1))
                for index in range(allocation)
            ]
            selected.extend(category_candidates[index] for index in indices)

    return sorted(selected, key=lambda item: (item.route_progress_km, item.place.stop_id))


def build_itinerary_shortlist(
    places: Sequence[OSMPlace],
    geometry: dict,
    limit: int = MAX_ITINERARY_SHORTLIST,
) -> list[ItineraryCandidate]:
    """Build a deterministic, category-aware shortlist for one Table request."""
    _validate_limit(limit, MAX_ITINERARY_SHORTLIST, "limit")
    return _select_balanced(_deduplicated_candidates(places, geometry), limit)


def attach_table_detours(
    candidates: Sequence[ItineraryCandidate],
    table: RouteTableResult,
    original_route_distance_km: float,
    original_route_duration_seconds: float,
    *,
    origin: tuple[float, float],
    destination: tuple[float, float],
) -> tuple[list[ItineraryCandidate], list[str]]:
    """Map OSRM matrix cells to individual candidate detour measurements.

    Matrix rows are requested as [origin, candidate 1, ... candidate N], and
    columns as [candidate 1, ... candidate N, destination]. Thus candidate i
    uses row 0/column i-1 for origin-to-candidate and row i/column N for
    candidate-to-destination. A null in any required cell leaves the candidate
    unvalidated. Signed differences are retained because endpoint snapping or
    route variation can make a measured via-stop route slightly shorter.
    """
    candidate_count = len(candidates)
    if candidate_count == 0:
        return [], []

    # Every detour uses both endpoints. Do not guess indices in a truncated table.
    if (len(table.sources) != candidate_count + 1 or len(table.destinations) != candidate_count + 1
            or not trusted_road_snap(origin, table.sources[0].location, table.sources[0].snap_distance_m)
            or not trusted_road_snap(destination, table.destinations[-1].location,
                                     table.destinations[-1].snap_distance_m)):
        return [], ["Road positions for the itinerary could not be verified."]

    measured: list[ItineraryCandidate] = []
    warnings: list[str] = []
    rejected = 0
    destination_column = candidate_count
    for index, candidate in enumerate(candidates, start=1):
        origin_column = index - 1
        values = (
            table.distances_km[0][origin_column],
            table.durations_seconds[0][origin_column],
            table.distances_km[index][destination_column],
            table.durations_seconds[index][destination_column],
        )
        if any(value is None for value in values):
            warnings.append(
                f"Itinerary candidate {candidate.place.stop_id} was not detour-validated "
                "because an OSRM Table leg was unreachable."
            )
            continue

        # Both entries represent the same submitted point. Individually plausible
        # snaps on opposite roads must not be spliced into one detour.
        point = (candidate.place.longitude, candidate.place.latitude)
        incoming = table.destinations[origin_column]
        outgoing = table.sources[index]
        if (not trusted_road_snap(point, incoming.location, incoming.snap_distance_m)
                or not trusted_road_snap(point, outgoing.location, outgoing.snap_distance_m)
                or incoming.location != outgoing.location):
            rejected += 1
            continue

        origin_distance, origin_duration, destination_distance, destination_duration = values
        via_distance = origin_distance + destination_distance
        via_duration = origin_duration + destination_duration
        measured.append(ItineraryCandidate(
            place=candidate.place,
            route_progress_km=candidate.route_progress_km,
            detour_distance_km=calculate_detour_distance(
                via_distance, original_route_distance_km
            ),
            detour_duration_seconds=calculate_detour_duration(
                via_duration, original_route_duration_seconds
            ),
        ))
    if rejected:
        noun = "visit" if rejected == 1 else "visits"
        warnings.append(f"Skipped {rejected} possible {noun} because road access could not be verified.")
    return measured, warnings


def select_balanced_itinerary_candidates(
    places: Sequence[OSMPlace],
    geometry: dict,
    max_stops: int = MAX_NON_FUEL_ITINERARY_STOPS,
) -> list[ItineraryCandidate]:
    """Select a route-ordered, category-balanced set of non-fuel places."""
    _validate_limit(max_stops, MAX_NON_FUEL_ITINERARY_STOPS, "max_stops")
    return _select_balanced(_deduplicated_candidates(places, geometry), max_stops)


def select_measured_itinerary_candidates(
    candidates: Sequence[ItineraryCandidate],
    max_detour_minutes: float,
    max_stops: int = MAX_NON_FUEL_ITINERARY_STOPS,
) -> tuple[list[ItineraryCandidate], int]:
    """Filter measured individual detours, then apply the balanced five-stop cap."""
    _validate_limit(max_stops, MAX_NON_FUEL_ITINERARY_STOPS, "max_stops")
    if (
        isinstance(max_detour_minutes, bool)
        or not isinstance(max_detour_minutes, (int, float))
        or not math.isfinite(max_detour_minutes)
    ):
        raise ValueError("max_detour_minutes must be a positive finite number")
    if max_detour_minutes <= 0:
        raise ValueError("max_detour_minutes must be a positive finite number")

    eligible = [
        candidate for candidate in candidates
        if candidate.detour_distance_km is not None
        and candidate.detour_duration_seconds is not None
        and candidate.detour_duration_seconds <= max_detour_minutes * 60
    ]
    over_limit_count = sum(
        candidate.detour_duration_seconds is not None
        and candidate.detour_duration_seconds > max_detour_minutes * 60
        for candidate in candidates
    )
    return _select_balanced(eligible, max_stops), over_limit_count


def build_measured_itinerary(
    candidates: Sequence[ItineraryCandidate],
    max_detour_minutes: float,
    max_stops: int = MAX_NON_FUEL_ITINERARY_STOPS,
) -> tuple[ItineraryResult, int]:
    """Build a route-ordered itinerary from validated individual detours."""
    selected, over_limit_count = select_measured_itinerary_candidates(
        candidates, max_detour_minutes, max_stops
    )
    if selected:
        summary = (
            f"Balanced itinerary with {len(selected)} non-fuel stops ordered by route progress. "
            "Each listed detour is measured separately against the original route."
        )
    else:
        summary = "No non-fuel candidates passed individual OSRM detour validation."
    return ItineraryResult(
        summary=summary,
        stops=[
            ItineraryStop(
                stop_id=candidate.place.stop_id,
                name=candidate.place.name,
                category=candidate.place.category,
                latitude=candidate.place.latitude,
                longitude=candidate.place.longitude,
                sequence=index,
                route_progress_km=candidate.route_progress_km,
                detour_distance_km=candidate.detour_distance_km,
                detour_duration_seconds=candidate.detour_duration_seconds,
                metadata=_selected_place_metadata(candidate.place.tags),
            )
            for index, candidate in enumerate(selected, start=1)
        ],
    ), over_limit_count


def build_itinerary(
    places: Sequence[OSMPlace],
    geometry: dict,
    max_stops: int = MAX_NON_FUEL_ITINERARY_STOPS,
) -> ItineraryResult:
    """Build a typed unvalidated itinerary for pure Phase 1 callers/tests."""
    candidates = select_balanced_itinerary_candidates(places, geometry, max_stops)
    if candidates:
        summary = (
            f"Balanced itinerary with {len(candidates)} non-fuel stops, ordered by route progress. "
            "Detours have not been evaluated."
        )
    else:
        summary = "No non-fuel itinerary stops were selected from available corridor places."
    return ItineraryResult(
        summary=summary,
        stops=[
            ItineraryStop(
                stop_id=candidate.place.stop_id,
                name=candidate.place.name,
                category=candidate.place.category,
                latitude=candidate.place.latitude,
                longitude=candidate.place.longitude,
                sequence=index,
                route_progress_km=candidate.route_progress_km,
            )
            for index, candidate in enumerate(candidates, start=1)
        ],
    )
