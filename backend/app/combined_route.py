"""Deterministic fuel replay for an already validated, ordered set of stops.

The caller must supply measured driving distances for this exact route. Progress
only determines order. It cannot measure driving distance between stops.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from fractions import Fraction
from itertools import pairwise
from math import fsum, isclose
from typing import Literal

from app.fuel import FULL_REFILL, SUPPORTED_FUEL_TYPES, SequentialFuelPlan, evaluate_fuel_station
from app.plan_validation import finite
from app.schemas import (
    CombinedFuelAssumptions, CombinedRouteDetails, ItineraryResult, PlanValidationStatus, TripPlanRequest,
)

Leg = tuple[str, str]


@dataclass(frozen=True)
class CombinedAssessment:
    status: Literal["not_assessed", "verified", "incomplete"]
    reason: Literal[
        "invalid_plan", "unsupported", "missing_measurement", "reserve_violation", "no_visits",
    ] | None = None
    failed_leg: Leg | None = None
    details: CombinedRouteDetails | None = None
    station_arrivals_l: Mapping[str, float] = field(default_factory=dict)


def ordered_stops(
    itinerary: ItineraryResult, fuel: SequentialFuelPlan, *, include_optional: bool = False,
) -> tuple[str, ...]:
    """Merge validated route progress, breaking ties by stable OSM ID as in planning."""
    stops = [(s.route_progress_km, s.stop_id) for s in itinerary.stops]
    stops.extend((s.route_progress_km, s.station.stop_id) for s in fuel.recommendations
                 if s.stop_kind == "required" or include_optional)
    if any(not finite(km) or km < 0 for km, _ in stops):
        raise ValueError("Invalid route progress")
    route = ("origin", *(key for _, key in sorted(stops)), "destination")
    if len(set(route)) != len(route):
        raise ValueError("Duplicate combined stop")
    return route


def recovery_candidate(
    itinerary: ItineraryResult, fuel: SequentialFuelPlan, failed_leg: Leg,
) -> ItineraryResult | None:
    """Drop one visit from the failing tank segment. Never drop the last visit."""
    if len(itinerary.stops) <= 1:
        return None
    visits = {s.stop_id: s for s in itinerary.stops}
    eligible = []
    for leg in pairwise(ordered_stops(itinerary, fuel)):
        arrival = leg[1]
        if arrival in visits:
            eligible.append(visits[arrival])
        if leg == failed_leg:
            break
        if arrival not in visits:
            eligible.clear()  # A required refill starts a new tank segment.
    else:
        return None
    if not eligible:
        return None
    # Individual detours rank trials only. Savings require a fresh ordered route.
    removed = min(eligible, key=lambda s: (-(s.detour_distance_km or 0), s.stop_id))
    retained = [s for s in itinerary.stops if s.stop_id != removed.stop_id]
    return ItineraryResult(
        stops=[s.model_copy(update={"sequence": i}) for i, s in enumerate(retained, 1)],
        summary=("One non-fuel stop." if len(retained) == 1 else
                 f"{len(retained)} non-fuel stops in route order."),
    )


def assess_combined_route(
    request: TripPlanRequest, itinerary: ItineraryResult, fuel: SequentialFuelPlan,
    validation: PlanValidationStatus, distances_km: Mapping[Leg, float | None], *,
    include_optional: bool = False,
) -> CombinedAssessment:
    """Check fuel at each arrival, including the destination, before any full refill.

    Verification is conditional on the planned refills being available. An optional
    station is neither visited nor credited unless the caller explicitly includes it.
    """
    vehicle = request.vehicle
    if vehicle.fuel_type.strip().casefold() not in SUPPORTED_FUEL_TYPES or fuel.status == "unsupported":
        return CombinedAssessment("not_assessed", "unsupported")
    if (validation not in ("valid", "repaired") or fuel.status not in ("complete", "not_required")
            or any(s.refill_assumption != FULL_REFILL or s.stop_kind not in ("optional", "required")
                   for s in fuel.recommendations)):
        return CombinedAssessment("not_assessed", "invalid_plan")
    try:
        route = ordered_stops(itinerary, fuel, include_optional=include_optional)
    except ValueError:
        return CombinedAssessment("not_assessed", "invalid_plan")
    stations = {s.station.stop_id for s in fuel.recommendations
                if s.stop_kind == "required" or include_optional}
    starting_l = vehicle.current_fuel_l
    segment_km = []
    measured_km = []
    arrivals = {}
    for leg in pairwise(route):
        distance = distances_km.get(leg)
        if not finite(distance) or distance < 0:
            return CombinedAssessment("not_assessed", "missing_measurement", leg)
        segment_km.append(distance)
        arrival = evaluate_fuel_station(
            current_fuel_l=starting_l, tank_capacity_l=vehicle.tank_capacity_l,
            mileage_kmpl=vehicle.mileage_kmpl, reserve_fraction=request.preferences.reserve_fraction,
            distance_to_station_km=fsum(segment_km),
        )
        reachable = arrival.reachable
        remaining_l = arrival.fuel_on_arrival_l
        # Close calls use the exact decimal inputs, never an extra fuel allowance.
        if isclose(arrival.fuel_on_arrival_l, arrival.reserve_fuel_l,
                   rel_tol=0, abs_tol=vehicle.tank_capacity_l * 1e-14):
            reserve = Fraction(str(vehicle.tank_capacity_l)) * Fraction(str(request.preferences.reserve_fraction))
            distance_km = sum(Fraction(str(km)) for km in segment_km)
            exact_l = Fraction(str(starting_l)) - distance_km / Fraction(str(vehicle.mileage_kmpl))
            reachable = exact_l >= reserve
            remaining_l = float(exact_l)
        if not reachable:
            break
        measured_km.append(distance)
        if leg[1] in stations:
            # Capture before refilling. Publish only if every remaining leg succeeds.
            arrivals[leg[1]] = remaining_l
            starting_l = vehicle.tank_capacity_l
            segment_km.clear()

    # Never publish a partial sum or use the base route plus individual detours.
    details = CombinedRouteDetails(
        verified_distance_km=fsum(measured_km) if reachable else None,
        fuel_assumptions=CombinedFuelAssumptions(
            mileage_kmpl=vehicle.mileage_kmpl, initial_fuel_l=vehicle.current_fuel_l,
            tank_capacity_l=vehicle.tank_capacity_l, reserve_fraction=request.preferences.reserve_fraction,
            reserve_l=arrival.reserve_fuel_l, optional_refills_included=include_optional,
        ),
    )
    if not reachable:
        return CombinedAssessment("incomplete", "reserve_violation", leg, details)
    return CombinedAssessment("verified", details=details, station_arrivals_l=arrivals)
