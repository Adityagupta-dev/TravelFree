from datetime import datetime
import math
from typing import Annotated, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, field_validator, model_validator


def _finite_numeric(value):
    """Reject booleans and non-finite/non-numeric values before Pydantic coercion."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("value must be a finite number")
    try:
        number = float(value)
    except (OverflowError, ValueError) as exc:
        raise ValueError("value must be a finite number") from exc
    if not math.isfinite(number):
        raise ValueError("value must be a finite number")
    return number


FiniteNumber = Annotated[float, BeforeValidator(_finite_numeric)]
NonNegativeNumber = Annotated[FiniteNumber, Field(ge=0)]
PlacesDiscoveryStatus = Literal["available", "unavailable"]
PlaceCategory = Literal[
    "fuel", "restaurant", "cafe", "viewpoint",
    "historical_attraction", "natural_attraction", "tourist_attraction",
]
ItineraryPlaceCategory = Literal[
    "restaurant", "cafe", "viewpoint", "historical_attraction",
    "natural_attraction", "tourist_attraction",
]
ItineraryMetadataKey = Literal[
    "cuisine", "historic", "tourism", "leisure", "natural", "description",
]


class VehicleInput(BaseModel):
    type: str = "car"
    fuel_type: str = "petrol"
    mileage_kmpl: FiniteNumber = Field(gt=0)
    tank_capacity_l: FiniteNumber = Field(gt=0)
    current_fuel_l: FiniteNumber = Field(ge=0)

    @model_validator(mode="after")
    def current_fuel_within_tank(self):
        if self.current_fuel_l > self.tank_capacity_l:
            raise ValueError("current_fuel_l cannot exceed tank_capacity_l")
        return self


class PreferencesInput(BaseModel):
    reserve_fraction: FiniteNumber = Field(default=0.15, ge=0, lt=1)
    max_detour_minutes: FiniteNumber = Field(default=15, gt=0)
    interests: list[str] = Field(default_factory=list)


class TripPlanRequest(BaseModel):
    origin: str
    destination: str
    departure_time: datetime | None = None
    vehicle: VehicleInput
    preferences: PreferencesInput = Field(default_factory=PreferencesInput)

    @field_validator("origin", "destination")
    @classmethod
    def location_not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("location cannot be blank")
        return value.strip()


class RouteResult(BaseModel):
    distance_km: NonNegativeNumber
    duration_minutes: NonNegativeNumber
    geometry: dict


class PlaceResult(BaseModel):
    stop_id: str
    name: str | None = None
    category: PlaceCategory
    latitude: Annotated[FiniteNumber, Field(ge=-90, le=90)]
    longitude: Annotated[FiniteNumber, Field(ge=-180, le=180)]


class FuelStopResult(BaseModel):
    station: PlaceResult
    stop_kind: Literal["required", "optional"]
    route_progress_km: NonNegativeNumber
    # Detour is a signed difference between two route measurements, so it can
    # legitimately be negative when OSRM snaps endpoints differently.
    detour_distance_km: FiniteNumber
    detour_duration_seconds: FiniteNumber
    fuel_on_arrival_l: NonNegativeNumber
    arrival_basis: Literal["fuel_only", "combined_route"] = "fuel_only"
    refill_assumption: str
    reason: str


class FuelAnalysis(BaseModel):
    safe_range_km: NonNegativeNumber
    estimated_fuel_required_l: NonNegativeNumber
    additional_fuel_required_l: NonNegativeNumber
    recommended_stops: list[FuelStopResult] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class ItineraryStop(BaseModel):
    stop_id: str
    name: str | None = None
    category: ItineraryPlaceCategory
    latitude: Annotated[FiniteNumber, Field(ge=-90, le=90)]
    longitude: Annotated[FiniteNumber, Field(ge=-180, le=180)]
    sequence: int = Field(ge=1)
    route_progress_km: NonNegativeNumber
    detour_distance_km: FiniteNumber | None = None
    # OSRM route variation can yield a signed difference, like distance.
    detour_duration_seconds: FiniteNumber | None = None
    metadata: dict[ItineraryMetadataKey, str] = Field(default_factory=dict)


class ItineraryResult(BaseModel):
    summary: str = ""
    stops: list[ItineraryStop] = Field(default_factory=list)


class StopExplanation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    stop_id: str
    explanation: str = Field(min_length=1)


class TripExplanationResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    summary: str
    stop_explanations: list[StopExplanation] = Field(default_factory=list)
    referenced_stop_ids: list[str] = Field(default_factory=list)


ExplanationContextId = Annotated[str, Field(
    strict=True, min_length=43, max_length=43, pattern=r"^[A-Za-z0-9_-]+$",
)]
ExplanationStatus = Literal["cached", "generated", "unavailable", "rate_limited", "invalid"]
ExplanationReason = Literal[
    "disabled", "provider_not_configured", "provider_timeout", "provider_error",
    "provider_authentication", "invalid_model", "invalid_provider_response",
    "storage_unavailable", "generation_in_progress", "generation_lease_lost", "provider_rate_limited",
    "daily_budget_exhausted", "context_unavailable", "context_invalid", "invalid_model_output",
]


class TripExplanationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    explanation_context_id: ExplanationContextId = Field(repr=False)


class TripExplanationResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: ExplanationStatus
    ai_explanation: TripExplanationResult | None = None
    reason: ExplanationReason | None = None
    retry_after_seconds: int | None = Field(default=None, strict=True, ge=0)

    @model_validator(mode="after")
    def consistent_outcome(self):
        if self.status in {"cached", "generated"}:
            if self.ai_explanation is None or not self.ai_explanation.summary.strip():
                raise ValueError("Successful explanations require a nonblank summary")
            if self.reason is not None or self.retry_after_seconds is not None:
                raise ValueError("Successful explanations cannot include failure details")
            return self

        allowed = {
            "unavailable": {"disabled", "provider_not_configured", "provider_timeout",
                            "provider_error", "provider_authentication", "invalid_model", "invalid_provider_response",
                            "storage_unavailable", "generation_in_progress",
                            "generation_lease_lost", "invalid_model_output"},
            "rate_limited": {"provider_rate_limited", "daily_budget_exhausted"},
            "invalid": {"context_unavailable", "context_invalid", "invalid_model_output"},
        }
        if self.ai_explanation is not None or self.reason not in allowed[self.status]:
            raise ValueError("Failure must have a matching reason and no explanation")
        if self.retry_after_seconds is not None and self.reason not in {
            "provider_rate_limited", "daily_budget_exhausted", "generation_in_progress",
        }:
            raise ValueError("Retry interval does not apply to this reason")
        return self


ItineraryStatus = Literal["selected", "no_candidates", "no_eligible_stops", "unavailable"]
PlanValidationStatus = Literal["valid", "repaired", "invalid"]


class PlanningOutcomes(BaseModel):
    # Conservative defaults for legacy contexts without outcome evidence.
    places_discovery_status: PlacesDiscoveryStatus = "unavailable"
    fuel_plan_status: Literal["not_required", "complete", "partial", "unavailable", "unsupported"] = "unavailable"
    itinerary_status: ItineraryStatus = "unavailable"
    validation_status: PlanValidationStatus = "invalid"
    combined_route_status: Literal["not_assessed", "verified", "incomplete"] = "not_assessed"


MAX_RECOVERY_ATTEMPTS = 2


class RemovedVisit(BaseModel):
    stop_id: str
    name: str | None


class CombinedFuelAssumptions(BaseModel):
    mileage_kmpl: FiniteNumber = Field(gt=0)
    tank_capacity_l: FiniteNumber = Field(gt=0)
    initial_fuel_l: NonNegativeNumber
    reserve_fraction: FiniteNumber = Field(ge=0, lt=1)
    reserve_l: NonNegativeNumber
    refill_policy: Literal["full_at_required_stops"] = "full_at_required_stops"
    optional_refills_included: bool = Field(strict=True)

    @model_validator(mode="after")
    def check_fuel_inputs(self):
        if self.initial_fuel_l > self.tank_capacity_l:
            raise ValueError("Initial fuel exceeds tank capacity")
        if not math.isclose(self.reserve_l, self.tank_capacity_l * self.reserve_fraction, rel_tol=1e-14):
            raise ValueError("Reserve does not match tank capacity and reserve fraction")
        return self


class CombinedRouteGeometry(BaseModel):
    type: Literal["LineString"]
    coordinates: list[tuple[
        Annotated[FiniteNumber, Field(ge=-180, le=180)],
        Annotated[FiniteNumber, Field(ge=-90, le=90)],
    ]] = Field(min_length=2)


class CombinedRouteDetails(BaseModel):
    verified_distance_km: NonNegativeNumber | None
    verified_duration_minutes: NonNegativeNumber | None = None
    verified_geometry: CombinedRouteGeometry | None = None
    fuel_assumptions: CombinedFuelAssumptions
    recovery_attempts: int = Field(default=0, ge=0, le=MAX_RECOVERY_ATTEMPTS, strict=True)
    removed_stops: list[RemovedVisit] = Field(default_factory=list)


class TripPlanResponse(PlanningOutcomes):
    combined_route: CombinedRouteDetails | None = None
    route: RouteResult
    fuel_analysis: FuelAnalysis
    places_discovery_status: PlacesDiscoveryStatus
    places: list[PlaceResult] = Field(default_factory=list)
    itinerary: ItineraryResult = Field(default_factory=ItineraryResult)
    ai_explanation: TripExplanationResult | None = None
    explanation_context_id: ExplanationContextId | None = Field(default=None, repr=False)
    warnings: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def check_combined_route(self):
        details = self.combined_route
        for stop in self.fuel_analysis.recommended_stops:
            combined = self.combined_route_status == "verified" and stop.stop_kind == "required"
            if (stop.arrival_basis == "combined_route") != combined:
                raise ValueError("Arrival basis must match the verified required refills")
        if (details is None) != (self.combined_route_status == "not_assessed"):
            raise ValueError("Only assessed routes have combined route details")
        if details is not None:
            verified = self.combined_route_status == "verified"
            if verified != (details.verified_distance_km is not None):
                raise ValueError("Only verified routes have a combined distance")
            if (verified != (details.verified_duration_minutes is not None)
                    or verified != (details.verified_geometry is not None)):
                raise ValueError("Only verified routes have combined geometry and driving time")
            if (self.validation_status not in ("valid", "repaired")
                    or self.fuel_plan_status not in ("complete", "not_required")
                    or self.itinerary_status != "selected" or not self.itinerary.stops):
                raise ValueError("Combined assessment requires validated fuel and visits")
            if details.fuel_assumptions.optional_refills_included:
                raise ValueError("Combined routes exclude optional refills")
            required = any(s.stop_kind == "required" for s in self.fuel_analysis.recommended_stops)
            if required != (self.fuel_plan_status == "complete"):
                raise ValueError("Fuel status disagrees with required refills")
            removed = {s.stop_id for s in details.removed_stops}
            retained = {s.stop_id for s in self.itinerary.stops}
            retained.update(s.station.stop_id for s in self.fuel_analysis.recommended_stops)
            if (len(removed) != len(details.removed_stops) or removed & retained
                    or (verified and len(removed) != details.recovery_attempts)
                    or (removed and (not verified or self.validation_status != "repaired"))):
                raise ValueError("Removed stops must match the verified recovery")
        return self
