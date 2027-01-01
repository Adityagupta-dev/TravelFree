"""Replay measured fuel legs and check optional stops before publication."""
from collections.abc import Mapping, Set
from dataclasses import dataclass, replace
from math import isfinite
from sys import float_info
from types import MappingProxyType

from app.fuel import (
    FULL_REFILL, OPTIONAL_DETOUR_KM, OPTIONAL_MARGIN_KM, SUPPORTED_FUEL_TYPES,
    FuelStationCandidate, FuelStopRecommendation, SequentialFuelPlan,
    UNSUPPORTED_FUEL_WARNING, headroom_km, optional_plan, required_plan, required_stop,
    classify_fuel_compatibility, evaluate_fuel_station, plan_fuel_stops, simulate_full_refill,
)
from app.itinerary import (
    MAX_NON_FUEL_ITINERARY_STOPS, NON_FUEL_CATEGORIES, ItineraryCandidate,
    _selected_place_metadata,
)
from app.places import OSMPlace
from app.schemas import ItineraryResult, PlanValidationStatus, TripPlanRequest


def finite(value: object) -> bool:
    return type(value) in (float, int) and abs(value) <= float_info.max and isfinite(value)


def capture_identity(place: OSMPlace) -> OSMPlace:
    """OSMPlace is frozen but its source tags are mutable. Detach shortlisted records only."""
    return replace(place, tags=MappingProxyType(dict(place.tags)))


def distinct_places(places: list[OSMPlace]) -> tuple[list[OSMPlace], set[str]]:
    """Keep identical repeats once. Conflicting identities are unusable in either branch."""
    by_id = {}
    conflicts = set()
    for place in places:
        if by_id.setdefault(place.stop_id, place) != place:
            conflicts.add(place.stop_id)
    return [place for key, place in by_id.items() if key not in conflicts], conflicts


@dataclass(frozen=True)
class PlanningEvidence:
    request: TripPlanRequest
    route: Mapping[str, float]
    originals: Mapping[str, OSMPlace]
    corridor_ids: Set[str]
    fuel: Mapping[str, FuelStationCandidate]
    legs: Mapping[tuple[str, str], float]
    visits: Mapping[str, ItineraryCandidate]
    optional_margin_km: float = OPTIONAL_MARGIN_KM
    optional_detour_km: float = OPTIONAL_DETOUR_KM

    def original(self, place: OSMPlace) -> bool:
        return (
            place.stop_id in self.corridor_ids
            and place.osm_type in ("node", "way", "relation")
            and type(place.osm_id) is int and place.osm_id > 0
            and place.stop_id == f"{place.osm_type}/{place.osm_id}"
            and self.originals.get(place.stop_id) == place
            and finite(place.latitude) and -90 <= place.latitude <= 90
            and finite(place.longitude) and -180 <= place.longitude <= 180
        )

    def fuel_candidates(self) -> list[FuelStationCandidate]:
        return [
            c for c in self.fuel.values()
            if self.original(c.station) and c.station.category == "fuel" and c.corridor_eligible is True
            and all(finite(v) and v >= 0 for v in (
                c.route_progress_km, c.origin_to_station_driving_distance_km,
                c.station_to_destination_driving_distance_km))
            and finite(c.detour_distance_km) and finite(c.detour_duration_seconds)
            and classify_fuel_compatibility(c.station.tags, self.request.vehicle.fuel_type)
            != "incompatible"
        ]

    def replan(self) -> SequentialFuelPlan:
        v = self.request.vehicle
        return plan_fuel_stops(
            fuel_type=v.fuel_type.strip().casefold(), current_fuel_l=v.current_fuel_l,
            tank_capacity_l=v.tank_capacity_l, mileage_kmpl=v.mileage_kmpl,
            reserve_fraction=self.request.preferences.reserve_fraction,
            station_candidates=self.fuel_candidates(),
            optional_refill_margin_km=self.optional_margin_km,
            max_optional_detour_km=self.optional_detour_km,
            destination_route_distance_km=self.route["distance_km"],
            station_to_station_distances_km={
                k: d for k, d in self.legs.items() if finite(d) and d >= 0
            },
        )


def _matches(stop: FuelStopRecommendation, candidate: FuelStationCandidate) -> bool:
    return (
        all(finite(value) for value in (
            stop.station.latitude, stop.station.longitude, stop.route_progress_km,
            stop.detour_distance_km, stop.detour_duration_seconds, stop.fuel_on_arrival_l,
        ))
        and type(stop.station.osm_id) is int
        and stop.station == candidate.station and stop.refill_assumption == FULL_REFILL
        and stop.route_progress_km == candidate.route_progress_km
        and stop.detour_distance_km == candidate.detour_distance_km
        and stop.detour_duration_seconds == candidate.detour_duration_seconds
    )


def replay_fuel(e: PlanningEvidence, plan: SequentialFuelPlan) -> SequentialFuelPlan:
    """Stop at the first unsupported leg. Never splice a downstream leg onto a prefix."""
    v = e.request.vehicle
    if v.fuel_type.strip().casefold() not in SUPPORTED_FUEL_TYPES:
        return SequentialFuelPlan((), (UNSUPPORTED_FUEL_WARNING,), "unsupported")
    params = dict(tank_capacity_l=v.tank_capacity_l, mileage_kmpl=v.mileage_kmpl,
                  reserve_fraction=e.request.preferences.reserve_fraction)
    direct = evaluate_fuel_station(current_fuel_l=v.current_fuel_l,
                                   distance_to_station_km=e.route["distance_km"], **params)
    if direct.reachable and not plan.recommendations:
        return SequentialFuelPlan((), (), "not_required")

    ordered = sorted(e.fuel_candidates(), key=lambda c: (c.route_progress_km, c.station.stop_id))
    eligible = {c.station.stop_id: c for c in ordered}
    if direct.reachable:
        # Independently check the optional stop against the first low-margin trigger.
        # A rejected optional stop cannot change direct reachability.
        empty = SequentialFuelPlan((), (), "not_required")
        if len(plan.recommendations) != 1:
            return empty
        stop = plan.recommendations[0]
        c = eligible.get(stop.station.stop_id)
        if (c is None or stop.stop_kind != "optional" or not _matches(stop, c)
                or c.detour_distance_km > e.optional_detour_km):
            return empty
        safe_km = (v.current_fuel_l - direct.reserve_fuel_l) * v.mileage_kmpl
        trigger = next((item for item in ordered
            if safe_km - item.origin_to_station_driving_distance_km < e.optional_margin_km
            and evaluate_fuel_station(
                current_fuel_l=v.current_fuel_l,
                distance_to_station_km=item.origin_to_station_driving_distance_km, **params
            ).reachable), None)
        arrival = evaluate_fuel_station(
            current_fuel_l=v.current_fuel_l,
            distance_to_station_km=c.origin_to_station_driving_distance_km, **params)
        after = simulate_full_refill(
            next_leg_distance_km=c.station_to_destination_driving_distance_km, **params)
        if (trigger is None or c.route_progress_km >= trigger.route_progress_km
                or not arrival.reachable or arrival.fuel_on_arrival_l != stop.fuel_on_arrival_l
                or headroom_km(direct, v.mileage_kmpl) >= e.optional_margin_km
                or not after.reachable
                or headroom_km(after, v.mileage_kmpl) < e.optional_margin_km):
            return empty
        return optional_plan(c, trigger, arrival, v.fuel_type, safe_km,
                             e.optional_margin_km, e.optional_detour_km)

    verified = []
    previous = None
    for stop in plan.recommendations:
        key = stop.station.stop_id
        c = eligible.pop(key, None)
        if c is None or stop.stop_kind != "required" or not _matches(stop, c):
            break
        if previous is None:
            distance = c.origin_to_station_driving_distance_km
        else:
            if (c.route_progress_km, key) <= (previous.route_progress_km, previous.station.stop_id):
                break
            distance = e.legs.get((previous.station.stop_id, key))
        if not finite(distance) or distance < 0:
            break
        arrival = evaluate_fuel_station(
            current_fuel_l=v.current_fuel_l if previous is None else v.tank_capacity_l,
            distance_to_station_km=distance, **params)
        if not arrival.reachable or arrival.fuel_on_arrival_l != stop.fuel_on_arrival_l:
            break
        after = simulate_full_refill(
            next_leg_distance_km=c.station_to_destination_driving_distance_km, **params)
        verified.append(required_stop(c, arrival, after, v.fuel_type))
        if after.reachable:
            return required_plan(verified, v.fuel_type, True, ordered, e.legs)
        previous = c
    return required_plan(verified, v.fuel_type, False, ordered, e.legs)


def checked_visits(e: PlanningEvidence, itinerary: ItineraryResult) -> ItineraryResult:
    """Filter by original measurement and identity, then restore order and sequence."""
    accepted = {}
    for stop in itinerary.stops:
        if (type(stop.sequence) is not int or not isinstance(stop.stop_id, str)
                or not all(finite(value) for value in (
                    stop.latitude, stop.longitude, stop.route_progress_km,
                    stop.detour_distance_km, stop.detour_duration_seconds,
                ))):
            continue
        c = e.visits.get(stop.stop_id)
        if c is None or stop.stop_id in accepted:
            continue
        p = c.place
        if (not e.original(p) or p.category not in NON_FUEL_CATEGORIES
                or (stop.stop_id, stop.name, stop.category, stop.latitude, stop.longitude)
                != (p.stop_id, p.name, p.category, p.latitude, p.longitude)
                or not finite(c.route_progress_km) or c.route_progress_km < 0
                or not finite(c.detour_distance_km) or not finite(c.detour_duration_seconds)
                or c.detour_duration_seconds > e.request.preferences.max_detour_minutes * 60
                or stop.route_progress_km != c.route_progress_km
                or stop.detour_distance_km != c.detour_distance_km
                or stop.detour_duration_seconds != c.detour_duration_seconds
                or stop.metadata != _selected_place_metadata(p.tags)):
            continue
        accepted[stop.stop_id] = stop
    ordered = sorted(accepted.values(), key=lambda s: (s.route_progress_km, s.stop_id))
    stops = [s.model_copy(update={"sequence": i}) for i, s in
             enumerate(ordered[:MAX_NON_FUEL_ITINERARY_STOPS], 1)]
    if stops == itinerary.stops:
        return itinerary
    return ItineraryResult(stops=stops, summary=f"{len(stops)} individually verified itinerary stops.")


def validate_plan(
    e: PlanningEvidence, fuel: SequentialFuelPlan, itinerary: ItineraryResult,
) -> tuple[SequentialFuelPlan, ItineraryResult, PlanValidationStatus, list[str]]:
    checked = replay_fuel(e, fuel)
    visits = checked_visits(e, itinerary)
    if checked == fuel and visits == itinerary:
        return fuel, itinerary, "valid", []

    warnings = []
    # Keep a complete replay, including when it stripped a redundant suffix.
    # Try the greedy selector once only when a broken sequence needs recovery.
    # A corrected description or warning alone does not invalidate a verified prefix.
    broken = checked.status != fuel.status or len(checked.recommendations) != len(fuel.recommendations)
    needs_replan = broken and (
        checked.status in ("partial", "unavailable")
        or (checked.status == "not_required" and not checked.recommendations)
    )
    repaired = e.replan() if needs_replan else checked
    if checked != fuel:
        warnings.append("Fuel recommendations were reassessed using measured legs only.")
    if visits != itinerary:
        warnings.append("Unverified itinerary stops excluded or order corrected.")

    final = replay_fuel(e, repaired)
    confirmed = checked_visits(e, visits)
    failed = final != repaired or confirmed != visits
    if checked.status == "partial" and final.status != "complete":
        # Prefer the original prefix unless the alternative proves a strict
        # extension of those same legs. Never concatenate unrelated sequences.
        prefix = checked.recommendations
        if final.recommendations[:len(prefix)] != prefix:
            final = replay_fuel(e, checked)
    if failed:
        warnings.append("Repair failed verification. Only independently verified results retained.")
        return final, confirmed, "invalid", warnings
    if broken and final.status in ("partial", "unavailable"):
        warnings.append("A complete fuel sequence could not be verified.")
        return final, confirmed, "invalid", warnings
    return final, confirmed, "repaired", warnings
