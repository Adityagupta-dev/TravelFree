"""Deterministic fuel calculations, independent of providers and web APIs."""

from collections.abc import Mapping
from dataclasses import dataclass
import math
from typing import Literal

from app.places import OSMPlace


FULL_REFILL = "MVP assumption: refill to tank capacity."
OPTIONAL_MARGIN_KM = 50
OPTIONAL_DETOUR_KM = 10
SUPPORTED_FUEL_TYPES = {"petrol", "diesel"}
UNSUPPORTED_FUEL_WARNING = (
    "Fuel recommendations are disabled for this fuel type. The litre-based "
    "fuel analysis is unsupported and must not be relied upon."
)
FuelCompatibility = Literal["compatible", "incompatible", "unknown"]


def classify_fuel_compatibility(tags: dict[str, str], fuel_type: str) -> FuelCompatibility:
    """Use only direct OSM evidence for the selected fuel. Explicit no wins."""
    fuel = fuel_type.strip().casefold()
    if fuel not in SUPPORTED_FUEL_TYPES or not isinstance(tags, dict):
        return "unknown"
    values = {
        value.strip().casefold() if isinstance(value, str) else ""
        for key, value in tags.items()
        if isinstance(key, str) and key.strip().casefold() == f"fuel:{fuel}"
    }
    if "no" in values:
        return "incompatible"
    return "compatible" if values == {"yes"} else "unknown"


@dataclass(frozen=True)
class FuelResult:
    safe_range_km: float
    estimated_fuel_required_l: float
    additional_fuel_required_l: float


@dataclass(frozen=True)
class FuelStationEvaluation:
    reserve_fuel_l: float
    fuel_used_l: float
    fuel_on_arrival_l: float
    reachable: bool
    reason: str


@dataclass(frozen=True)
class RefillSimulationResult:
    starting_fuel_l: float
    reserve_fuel_l: float
    fuel_used_l: float
    fuel_on_arrival_l: float
    reachable: bool
    reason: str


@dataclass(frozen=True)
class FuelStationCandidate:
    station: OSMPlace
    route_progress_km: float
    origin_to_station_driving_distance_km: float
    station_to_destination_driving_distance_km: float
    detour_distance_km: float
    detour_duration_seconds: float
    corridor_eligible: bool


@dataclass(frozen=True)
class FuelStopRecommendation:
    station: OSMPlace
    stop_kind: str
    route_progress_km: float
    detour_distance_km: float
    detour_duration_seconds: float
    fuel_on_arrival_l: float
    refill_assumption: str
    reason: str


@dataclass(frozen=True)
class SequentialFuelPlan:
    recommendations: tuple[FuelStopRecommendation, ...]
    warnings: tuple[str, ...]
    status: Literal["not_required", "complete", "partial", "unavailable", "unsupported"] = "unavailable"


def _finite_number(name: str, value: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be numeric")
    try:
        number = float(value)
    except (OverflowError, ValueError) as exc:
        raise ValueError(f"{name} must be finite") from exc
    if not math.isfinite(number):
        raise ValueError(f"{name} must be finite")
    return number


def _validated_station_inputs(
    *, tank_capacity_l: float, mileage_kmpl: float, reserve_fraction: float
) -> tuple[float, float, float]:
    tank_capacity = _finite_number("tank_capacity_l", tank_capacity_l)
    mileage = _finite_number("mileage_kmpl", mileage_kmpl)
    reserve = _finite_number("reserve_fraction", reserve_fraction)
    if tank_capacity <= 0:
        raise ValueError("tank_capacity_l must be positive")
    if mileage <= 0:
        raise ValueError("mileage_kmpl must be positive")
    if not 0 <= reserve < 1:
        raise ValueError("reserve_fraction must be in [0, 1)")
    return tank_capacity, mileage, reserve


def evaluate_fuel_station(
    *,
    current_fuel_l: float,
    tank_capacity_l: float,
    mileage_kmpl: float,
    reserve_fraction: float,
    distance_to_station_km: float,
) -> FuelStationEvaluation:
    """Evaluate whether a station can be reached while retaining reserve."""
    current_fuel = _finite_number("current_fuel_l", current_fuel_l)
    tank_capacity, mileage, reserve_fraction = _validated_station_inputs(
        tank_capacity_l=tank_capacity_l,
        mileage_kmpl=mileage_kmpl,
        reserve_fraction=reserve_fraction,
    )
    distance = _finite_number("distance_to_station_km", distance_to_station_km)
    if current_fuel < 0:
        raise ValueError("current_fuel_l must be non-negative")
    if current_fuel > tank_capacity:
        raise ValueError("current_fuel_l cannot exceed tank_capacity_l")
    if distance < 0:
        raise ValueError("distance_to_station_km must be non-negative")

    reserve_fuel_l = tank_capacity * reserve_fraction
    fuel_used_l = distance / mileage
    fuel_on_arrival_l = current_fuel - fuel_used_l
    reachable = fuel_on_arrival_l >= reserve_fuel_l
    reason = (
        "Reachable while preserving the configured reserve."
        if reachable
        else "Not reachable while preserving the configured reserve."
    )
    return FuelStationEvaluation(
        reserve_fuel_l=reserve_fuel_l,
        fuel_used_l=fuel_used_l,
        fuel_on_arrival_l=fuel_on_arrival_l,
        reachable=reachable,
        reason=reason,
    )


def simulate_full_refill(
    *,
    tank_capacity_l: float,
    mileage_kmpl: float,
    reserve_fraction: float,
    next_leg_distance_km: float,
) -> RefillSimulationResult:
    """Simulate the next leg assuming a refill to full tank capacity."""
    tank_capacity, mileage, reserve_fraction = _validated_station_inputs(
        tank_capacity_l=tank_capacity_l,
        mileage_kmpl=mileage_kmpl,
        reserve_fraction=reserve_fraction,
    )
    distance = _finite_number("next_leg_distance_km", next_leg_distance_km)
    if distance < 0:
        raise ValueError("next_leg_distance_km must be non-negative")

    fuel_used_l = distance / mileage
    reserve_fuel_l = tank_capacity * reserve_fraction
    fuel_on_arrival_l = tank_capacity - fuel_used_l
    reachable = fuel_on_arrival_l >= reserve_fuel_l
    reason = (
        "Assuming a refill to tank capacity, the next leg is reachable while preserving reserve."
        if reachable
        else "Assuming a refill to tank capacity, the next leg is not reachable while preserving reserve."
    )
    return RefillSimulationResult(
        starting_fuel_l=tank_capacity,
        reserve_fuel_l=reserve_fuel_l,
        fuel_used_l=fuel_used_l,
        fuel_on_arrival_l=fuel_on_arrival_l,
        reachable=reachable,
        reason=reason,
    )


def headroom_km(result: FuelStationEvaluation | RefillSimulationResult, mileage: float) -> float:
    """Distance available above the configured reserve at arrival."""
    return (result.fuel_on_arrival_l - result.reserve_fuel_l) * mileage


def availability_warning(station: OSMPlace, fuel_type: str) -> str:
    if classify_fuel_compatibility(station.tags, fuel_type) == "unknown":
        return (f"{fuel_type.strip().capitalize()} availability at {station.stop_id} "
                "is unconfirmed. Verify before relying on this stop.")
    return ""


def optional_plan(
    early_station: FuelStationCandidate, trigger_station: FuelStationCandidate,
    arrival: FuelStationEvaluation, fuel_type: str, safe_range_km: float,
    margin: float, max_optional_detour: float,
) -> SequentialFuelPlan:
    """Describe a verified optional stop using only the checked measurements."""
    warning = availability_warning(early_station.station, fuel_type)
    return SequentialFuelPlan(
        status="not_required",
        recommendations=(FuelStopRecommendation(
            station=early_station.station,
            stop_kind="optional",
            route_progress_km=early_station.route_progress_km,
            detour_distance_km=early_station.detour_distance_km,
            detour_duration_seconds=early_station.detour_duration_seconds,
            fuel_on_arrival_l=arrival.fuel_on_arrival_l,
            refill_assumption=FULL_REFILL,
            reason=(
                "Optional early refill: later mapped station "
                f"{trigger_station.station.stop_id} would leave "
                f"{safe_range_km - trigger_station.origin_to_station_driving_distance_km:.1f} km "
                f"of safe-range headroom, below the configured {margin:g} km margin. "
                f"Earlier station {early_station.station.stop_id} is reachable while "
                "preserving reserve and its reported detour difference of "
                f"{early_station.detour_distance_km:.2f} km is within the "
                f"{max_optional_detour:g} km optional detour limit."
                f" A full refill restores at least {margin:g} km of headroom "
                "above reserve at the destination."
            ) + (f" {warning}" if warning else ""),
        ),),
        warnings=(warning,) if warning else (),
    )


def required_stop(
    candidate: FuelStationCandidate, arrival: FuelStationEvaluation,
    post_refill: RefillSimulationResult, fuel_type: str,
) -> FuelStopRecommendation:
    reason = (
        "Required refuel: the destination is beyond current safe range; "
        "this station is reachable while preserving reserve, and a full "
        "refill makes the destination leg reachable."
        if post_refill.reachable
        else "Required refuel: the destination remains beyond safe range "
        "after a full refill; another measured station-to-station leg is needed."
    )
    warning = availability_warning(candidate.station, fuel_type)
    if warning:
        reason += f" {warning}"
    return FuelStopRecommendation(
        station=candidate.station,
        stop_kind="required",
        route_progress_km=candidate.route_progress_km,
        detour_distance_km=candidate.detour_distance_km,
        detour_duration_seconds=candidate.detour_duration_seconds,
        fuel_on_arrival_l=arrival.fuel_on_arrival_l,
        refill_assumption=FULL_REFILL,
        reason=reason,
    )


def required_plan(
    recommendations: list[FuelStopRecommendation], fuel_type: str, complete: bool,
    ordered: list[FuelStationCandidate], legs: Mapping[tuple[str, str], float],
) -> SequentialFuelPlan:
    """Regenerate diagnostics from the retained sequence, never from discarded stops."""
    warnings = [message for stop in recommendations
                if (message := availability_warning(stop.station, fuel_type))]
    if complete:
        return SequentialFuelPlan(tuple(recommendations), tuple(warnings), "complete")
    if recommendations:
        last = recommendations[-1]
        for candidate in ordered:
            pair = (last.station.stop_id, candidate.station.stop_id)
            if (candidate.route_progress_km, pair[1]) > (last.route_progress_km, pair[0]) and pair not in legs:
                warnings.append(
                    "Cannot evaluate the next station leg because measured OSRM "
                    f"distance {pair[0]} -> {pair[1]} is missing; no origin-based "
                    "distance was reused."
                )
    if not ordered:
        warnings.append(
            "No corridor-eligible mapped fuel station candidate was supplied; "
            "this does not establish that no real station exists."
        )
    elif not recommendations:
        warnings.append(
            "No supplied corridor-eligible mapped station could be confirmed "
            "reachable while preserving reserve; this does not establish that "
            "no real station exists."
        )
    else:
        warnings.append(
            "The available station data does not establish a complete safe route "
            "to the destination; verify additional mapped stations and measured legs."
        )
    return SequentialFuelPlan(tuple(recommendations), tuple(warnings),
                              "partial" if recommendations else "unavailable")


def plan_fuel_stops(
    *,
    current_fuel_l: float,
    tank_capacity_l: float,
    mileage_kmpl: float,
    reserve_fraction: float,
    station_candidates: list[FuelStationCandidate],
    destination_route_distance_km: float,
    fuel_type: str = "petrol",
    optional_refill_margin_km: float = OPTIONAL_MARGIN_KM,
    max_optional_detour_km: float = OPTIONAL_DETOUR_KM,
    station_to_station_distances_km: dict[tuple[str, str], float] | None = None,
) -> SequentialFuelPlan:
    """Plan deterministic required stops and at most one optional early refill.

    Pairwise station distances must be measured OSRM driving distances keyed by
    (from_stop_id, to_stop_id). They are required to evaluate legs after a
    previous station; origin-to-station distances are never reused for that.
    """
    fuel_type = fuel_type.strip().casefold()
    if fuel_type not in SUPPORTED_FUEL_TYPES:
        return SequentialFuelPlan((), (UNSUPPORTED_FUEL_WARNING,), "unsupported")
    current_fuel = _finite_number("current_fuel_l", current_fuel_l)
    tank_capacity, mileage, reserve_fraction = _validated_station_inputs(
        tank_capacity_l=tank_capacity_l,
        mileage_kmpl=mileage_kmpl,
        reserve_fraction=reserve_fraction,
    )
    destination_distance = _finite_number(
        "destination_route_distance_km", destination_route_distance_km
    )
    margin = _finite_number("optional_refill_margin_km", optional_refill_margin_km)
    max_optional_detour = _finite_number(
        "max_optional_detour_km", max_optional_detour_km
    )
    if current_fuel < 0:
        raise ValueError("current_fuel_l must be non-negative")
    if current_fuel > tank_capacity:
        raise ValueError("current_fuel_l cannot exceed tank_capacity_l")
    if destination_distance < 0:
        raise ValueError("destination_route_distance_km must be non-negative")
    if margin < 25:
        raise ValueError("optional_refill_margin_km must be at least 25 km")
    if max_optional_detour < 0:
        raise ValueError("max_optional_detour_km must be non-negative")
    if not isinstance(station_candidates, list):
        raise ValueError("station_candidates must be a list")

    pairwise_distances = (
        {} if station_to_station_distances_km is None else station_to_station_distances_km
    )
    if not isinstance(pairwise_distances, dict):
        raise ValueError("station_to_station_distances_km must be a dictionary")
    for pair, distance in pairwise_distances.items():
        if (
            not isinstance(pair, tuple)
            or len(pair) != 2
            or any(not isinstance(stop_id, str) for stop_id in pair)
        ):
            raise ValueError("station-to-station distance keys must be stop_id pairs")
        validated_distance = _finite_number("station-to-station distance", distance)
        if validated_distance < 0:
            raise ValueError("station-to-station distances must be non-negative")

    unique_candidates = {}
    for candidate in station_candidates:
        if not isinstance(candidate, FuelStationCandidate):
            raise ValueError("each candidate must be a FuelStationCandidate")
        if not isinstance(candidate.station, OSMPlace):
            raise ValueError("candidate station must be an OSMPlace")
        if candidate.station.category != "fuel":
            raise ValueError("candidate OSMPlace must have category 'fuel'")
        if not isinstance(candidate.corridor_eligible, bool):
            raise ValueError("candidate corridor_eligible must be a boolean")

        route_progress = _finite_number("route_progress_km", candidate.route_progress_km)
        origin_distance = _finite_number(
            "origin_to_station_driving_distance_km",
            candidate.origin_to_station_driving_distance_km,
        )
        station_destination_distance = _finite_number(
            "station_to_destination_driving_distance_km",
            candidate.station_to_destination_driving_distance_km,
        )
        detour_distance = _finite_number("detour_distance_km", candidate.detour_distance_km)
        detour_duration = _finite_number(
            "detour_duration_seconds", candidate.detour_duration_seconds
        )
        if route_progress < 0 or origin_distance < 0 or station_destination_distance < 0:
            raise ValueError("route progress and driving distances must be non-negative")
        # Detour metrics are preserved as supplied, including negative differences.
        normalized_candidate = FuelStationCandidate(
            station=candidate.station,
            route_progress_km=route_progress,
            origin_to_station_driving_distance_km=origin_distance,
            station_to_destination_driving_distance_km=station_destination_distance,
            detour_distance_km=detour_distance,
            detour_duration_seconds=detour_duration,
            corridor_eligible=candidate.corridor_eligible,
        )
        unique_candidates.setdefault(candidate.station.stop_id, normalized_candidate)

    compatibility = {
        stop_id: classify_fuel_compatibility(candidate.station.tags, fuel_type)
        for stop_id, candidate in unique_candidates.items()
    }

    ordered = sorted(
        (candidate for stop_id, candidate in unique_candidates.items()
         if candidate.corridor_eligible and compatibility[stop_id] != "incompatible"),
        key=lambda candidate: (candidate.route_progress_km, candidate.station.stop_id),
    )
    destination_evaluation = evaluate_fuel_station(
        current_fuel_l=current_fuel,
        tank_capacity_l=tank_capacity,
        mileage_kmpl=mileage,
        reserve_fraction=reserve_fraction,
        distance_to_station_km=destination_distance,
    )

    if destination_evaluation.reachable:
        # Headroom is the distance available from arrival fuel above reserve.
        # Only suggest a refill if it restores the configured destination
        # margin that the direct trip would otherwise fall short of.
        if headroom_km(destination_evaluation, mileage) >= margin:
            return SequentialFuelPlan((), (), "not_required")

        def restores_margin(candidate: FuelStationCandidate) -> bool:
            after = simulate_full_refill(
                tank_capacity_l=tank_capacity,
                mileage_kmpl=mileage,
                reserve_fraction=reserve_fraction,
                next_leg_distance_km=candidate.station_to_destination_driving_distance_km,
            )
            return after.reachable and headroom_km(after, mileage) >= margin

        safe_range_km = (current_fuel - destination_evaluation.reserve_fuel_l) * mileage
        trigger_station = next(
            (
                candidate
                for candidate in ordered
                if evaluate_fuel_station(
                    current_fuel_l=current_fuel,
                    tank_capacity_l=tank_capacity,
                    mileage_kmpl=mileage,
                    reserve_fraction=reserve_fraction,
                    distance_to_station_km=(
                        candidate.origin_to_station_driving_distance_km
                    ),
                ).reachable
                and safe_range_km - candidate.origin_to_station_driving_distance_km < margin
            ),
            None,
        )
        if trigger_station is not None:
            earlier_candidates = [
                candidate
                for candidate in ordered
                if candidate.route_progress_km < trigger_station.route_progress_km
                and candidate.detour_distance_km <= max_optional_detour
                and evaluate_fuel_station(
                    current_fuel_l=current_fuel,
                    tank_capacity_l=tank_capacity,
                    mileage_kmpl=mileage,
                    reserve_fraction=reserve_fraction,
                    distance_to_station_km=(
                        candidate.origin_to_station_driving_distance_km
                    ),
                ).reachable
                and restores_margin(candidate)
            ]
            if earlier_candidates:
                early_station = min(
                    earlier_candidates,
                    key=lambda candidate: (
                        compatibility[candidate.station.stop_id] == "unknown",
                        candidate.detour_duration_seconds,
                        candidate.detour_distance_km,
                        candidate.route_progress_km,
                        candidate.station.stop_id,
                    ),
                )
                arrival = evaluate_fuel_station(
                    current_fuel_l=current_fuel,
                    tank_capacity_l=tank_capacity,
                    mileage_kmpl=mileage,
                    reserve_fraction=reserve_fraction,
                    distance_to_station_km=early_station.origin_to_station_driving_distance_km,
                )
                return optional_plan(early_station, trigger_station, arrival, fuel_type,
                                     safe_range_km, margin, max_optional_detour)
        return SequentialFuelPlan((), (), "not_required")

    recommendations = []
    previous_station = None
    fuel_at_current_position = current_fuel
    remaining_candidates = ordered

    while remaining_candidates:
        feasible = []
        for candidate in remaining_candidates:
            if previous_station is None:
                distance_to_candidate = candidate.origin_to_station_driving_distance_km
            else:
                pair = (previous_station.station.stop_id, candidate.station.stop_id)
                if pair not in pairwise_distances:
                    continue
                distance_to_candidate = _finite_number(
                    "station-to-station distance", pairwise_distances[pair]
                )

            arrival = evaluate_fuel_station(
                current_fuel_l=fuel_at_current_position,
                tank_capacity_l=tank_capacity,
                mileage_kmpl=mileage,
                reserve_fraction=reserve_fraction,
                distance_to_station_km=distance_to_candidate,
            )
            if not arrival.reachable:
                continue

            post_refill = simulate_full_refill(
                tank_capacity_l=tank_capacity,
                mileage_kmpl=mileage,
                reserve_fraction=reserve_fraction,
                next_leg_distance_km=candidate.station_to_destination_driving_distance_km,
            )
            feasible.append((candidate, arrival, post_refill))

        if not feasible:
            break

        # Prefer stations that finish the remaining destination leg after a
        # full refill. If this trip still needs another stop, retain the
        # existing multi-stop behavior and choose among reachable candidates.
        completing = [item for item in feasible if item[2].reachable]
        selection_pool = completing or feasible
        candidate, arrival, post_refill = min(
            selection_pool,
            key=lambda item: (
                compatibility[item[0].station.stop_id] == "unknown",
                item[0].detour_distance_km,
                item[0].detour_duration_seconds,
                item[0].station.stop_id,
            ),
        )
        recommendations.append(required_stop(candidate, arrival, post_refill, fuel_type))
        if post_refill.reachable:
            return required_plan(recommendations, fuel_type, True, ordered, pairwise_distances)

        candidate_index = remaining_candidates.index(candidate)
        remaining_candidates = remaining_candidates[candidate_index + 1:]
        previous_station = candidate
        fuel_at_current_position = tank_capacity

    return required_plan(recommendations, fuel_type, False, ordered, pairwise_distances)


class FuelMeasurementError(ValueError):
    """The supplied vehicle values cannot yield representable fuel figures."""


def calculate_fuel(
    *,
    distance_km: float,
    mileage_kmpl: float,
    tank_capacity_l: float,
    current_fuel_l: float,
    reserve_fraction: float = 0.15,
) -> FuelResult:
    """Return safe range, journey consumption, and fuel gap separately.

    Additional fuel is the amount needed to cover journey consumption while
    retaining the configured reserve at the destination.
    """
    if distance_km < 0:
        raise ValueError("distance_km must be non-negative")
    if mileage_kmpl <= 0:
        raise ValueError("mileage_kmpl must be positive")
    if tank_capacity_l <= 0:
        raise ValueError("tank_capacity_l must be positive")
    if not 0 <= current_fuel_l <= tank_capacity_l:
        raise ValueError("current_fuel_l must be between zero and tank capacity")
    if not 0 <= reserve_fraction < 1:
        raise ValueError("reserve_fraction must be in [0, 1)")

    reserve_l = tank_capacity_l * reserve_fraction
    usable_fuel_l = max(0.0, current_fuel_l - reserve_l)
    safe_range_km = usable_fuel_l * mileage_kmpl
    journey_fuel_l = distance_km / mileage_kmpl
    additional_fuel_l = max(0.0, journey_fuel_l + reserve_l - current_fuel_l)
    if not all(math.isfinite(value) for value in (
        safe_range_km, journey_fuel_l, additional_fuel_l, tank_capacity_l * mileage_kmpl,
    )):
        raise FuelMeasurementError("Vehicle inputs produce fuel figures outside the supported range.")
    return FuelResult(safe_range_km, journey_fuel_l, additional_fuel_l)
