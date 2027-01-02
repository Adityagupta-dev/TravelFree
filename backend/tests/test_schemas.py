import pytest
from pydantic import ValidationError

from app.schemas import (
    FuelAnalysis,
    FuelStopResult,
    ItineraryResult,
    ItineraryStop,
    PlaceResult,
    TripExplanationRequest,
    TripExplanationResponse,
    TripPlanRequest,
    TripPlanResponse,
    VehicleInput,
)


def valid_place():
    return {
        "stop_id": "node/123",
        "name": "Example Fuel",
        "category": "fuel",
        "latitude": 19.1,
        "longitude": 72.8,
    }


def valid_fuel_stop():
    return {
        "station": valid_place(),
        "stop_kind": "required",
        "route_progress_km": 120.0,
        "detour_distance_km": -0.5,
        "detour_duration_seconds": 90.0,
        "fuel_on_arrival_l": 8.5,
        "refill_assumption": "MVP assumption: refill to tank capacity.",
        "reason": "Reachable while preserving reserve.",
    }


def valid_trip_response():
    return {
        "places_discovery_status": "available",
        "route": {
            "distance_km": 541,
            "duration_minutes": 500,
            "geometry": {"type": "LineString", "coordinates": []},
        },
        "fuel_analysis": {
            "safe_range_km": 100,
            "estimated_fuel_required_l": 27.05,
            "additional_fuel_required_l": 19.55,
            "recommended_stops": [valid_fuel_stop()],
            "warnings": [],
        },
        "places": [valid_place()],
    }


def test_typed_response_models_serialize_nested_place_and_fuel_stop():
    response = TripPlanResponse.model_validate(valid_trip_response())
    dumped = response.model_dump()

    assert isinstance(response.places[0], PlaceResult)
    assert isinstance(response.fuel_analysis, FuelAnalysis)
    assert isinstance(response.fuel_analysis.recommended_stops[0], FuelStopResult)
    assert dumped["places"][0]["stop_id"] == "node/123"
    assert dumped["fuel_analysis"]["recommended_stops"][0]["stop_kind"] == "required"
    # Signed detour differences are retained as reported by OSRM.
    assert dumped["fuel_analysis"]["recommended_stops"][0]["detour_distance_km"] == -0.5
    assert dumped["itinerary"] == {"summary": "", "stops": []}


def test_typed_itinerary_response_serializes_route_order_and_unknown_detours():
    data = valid_trip_response()
    data["itinerary"] = {
        "summary": "Balanced itinerary with one non-fuel stop.",
        "stops": [{
            "stop_id": "way/456",
            "name": "Fort",
            "category": "historical_attraction",
            "latitude": 18.5,
            "longitude": 73.8,
            "sequence": 1,
            "route_progress_km": 125.4,
        }],
    }

    response = TripPlanResponse.model_validate(data)
    dumped = response.model_dump()

    assert isinstance(response.itinerary, ItineraryResult)
    assert isinstance(response.itinerary.stops[0], ItineraryStop)
    assert dumped["itinerary"]["stops"][0]["route_progress_km"] == 125.4
    assert dumped["itinerary"]["stops"][0]["detour_distance_km"] is None
    assert dumped["itinerary"]["stops"][0]["detour_duration_seconds"] is None
    assert dumped["itinerary"]["stops"][0]["metadata"] == {}


def test_itinerary_detour_duration_preserves_signed_measurement():
    data = valid_trip_response()
    data["itinerary"] = {
        "summary": "Individually measured detour.",
        "stops": [{
            "stop_id": "node/789",
            "category": "cafe",
            "latitude": 18.5,
            "longitude": 73.8,
            "sequence": 1,
            "route_progress_km": 125.4,
            "detour_distance_km": -0.2,
            "detour_duration_seconds": -12.0,
        }],
    }

    stop = TripPlanResponse.model_validate(data).itinerary.stops[0]

    assert stop.detour_distance_km == -0.2
    assert stop.detour_duration_seconds == -12.0


@pytest.mark.parametrize("category", [
    "fuel", "restaurant", "cafe", "viewpoint", "historical_attraction",
    "natural_attraction", "tourist_attraction",
])
def test_place_response_accepts_all_supported_categories(category):
    data = valid_place()
    data["category"] = category
    assert PlaceResult.model_validate(data).category == category


@pytest.mark.parametrize("stop_kind", ["mandatory", "", "REQUIRED", None])
def test_fuel_stop_rejects_invalid_stop_kind(stop_kind):
    data = valid_fuel_stop()
    data["stop_kind"] = stop_kind
    with pytest.raises(ValidationError):
        FuelStopResult.model_validate(data)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("latitude", -90.01),
        ("latitude", 90.01),
        ("longitude", -180.01),
        ("longitude", 180.01),
    ],
)
def test_place_rejects_out_of_range_coordinates(field, value):
    data = valid_place()
    data[field] = value
    with pytest.raises(ValidationError):
        PlaceResult.model_validate(data)


@pytest.mark.parametrize("value", [True, False, float("nan"), float("inf"), -float("inf"), "12"])
@pytest.mark.parametrize("field", ["latitude", "longitude"])
def test_place_rejects_boolean_non_numeric_and_non_finite_coordinates(field, value):
    data = valid_place()
    data[field] = value
    with pytest.raises(ValidationError):
        PlaceResult.model_validate(data)


@pytest.mark.parametrize(
    "field",
    ["route_progress_km", "fuel_on_arrival_l"],
)
@pytest.mark.parametrize("value", [True, float("nan"), float("inf"), -1])
def test_fuel_stop_rejects_invalid_non_negative_numeric_fields(field, value):
    data = valid_fuel_stop()
    data[field] = value
    with pytest.raises(ValidationError):
        FuelStopResult.model_validate(data)


@pytest.mark.parametrize("value", [True, float("nan"), float("inf"), "-2"])
def test_signed_duration_rejects_invalid_values(value):
    with pytest.raises(ValidationError):
        FuelStopResult.model_validate({**valid_fuel_stop(), "detour_duration_seconds": value})


@pytest.mark.parametrize("value", [True, float("nan"), float("inf"), "-2"])
def test_detour_distance_rejects_boolean_non_numeric_and_non_finite_values(value):
    data = valid_fuel_stop()
    data["detour_distance_km"] = value
    with pytest.raises(ValidationError):
        FuelStopResult.model_validate(data)


def test_existing_request_models_and_defaults_remain_compatible():
    request = TripPlanRequest(
        origin=" Mumbai ",
        destination="Panaji",
        vehicle={
            "mileage_kmpl": 18,
            "tank_capacity_l": 45,
            "current_fuel_l": 20,
        },
    )
    assert request.origin == "Mumbai"
    assert request.preferences.reserve_fraction == 0.15
    assert request.preferences.max_detour_minutes == 15
    assert request.preferences.interests == []
    assert request.departure_time is None
    assert VehicleInput.model_validate(request.vehicle.model_dump()) == request.vehicle


def test_existing_response_defaults_remain_compatible():
    response_data = valid_trip_response()
    del response_data["places"]
    del response_data["fuel_analysis"]["recommended_stops"]
    response = TripPlanResponse.model_validate(response_data)
    assert response.places == []
    assert response.fuel_analysis.recommended_stops == []
    assert response.warnings == []


def test_discovery_status_rejects_unknown_values():
    data = valid_trip_response()
    data["places_discovery_status"] = "complete"
    with pytest.raises(ValidationError):
        TripPlanResponse.model_validate(data)


@pytest.mark.parametrize("value", [True, float("nan"), float("inf"), -1])
@pytest.mark.parametrize("field", ["distance_km", "duration_minutes"])
def test_route_metrics_reject_invalid_non_negative_numbers(field, value):
    route = {
        "distance_km": 100.0,
        "duration_minutes": 90.0,
        "geometry": {"type": "LineString", "coordinates": []},
    }
    route[field] = value
    with pytest.raises(ValidationError):
        TripPlanResponse.model_validate({
            "places_discovery_status": "available",
            "route": route,
            "fuel_analysis": {
                "safe_range_km": 100,
                "estimated_fuel_required_l": 5,
                "additional_fuel_required_l": 0,
            },
        })


@pytest.mark.parametrize("value", [True, float("nan"), float("inf"), -1])
@pytest.mark.parametrize(
    "field",
    ["safe_range_km", "estimated_fuel_required_l", "additional_fuel_required_l"],
)
def test_fuel_analysis_metrics_reject_invalid_non_negative_numbers(field, value):
    data = {
        "safe_range_km": 100.0,
        "estimated_fuel_required_l": 5.0,
        "additional_fuel_required_l": 0.0,
    }
    data[field] = value
    with pytest.raises(ValidationError):
        FuelAnalysis.model_validate(data)


@pytest.mark.parametrize("reference", ["", "x" * 42, "x" * 44, "x" * 42 + "/", 123])
def test_invalid_explanation_reference(reference):
    with pytest.raises(ValidationError):
        TripExplanationRequest(explanation_context_id=reference)


@pytest.mark.parametrize("field", ["itinerary", "fuel_stops", "place_enrichments", "prompt", "model"])
def test_explanation_request_only_accepts_reference(field):
    with pytest.raises(ValidationError):
        TripExplanationRequest.model_validate({"explanation_context_id": "a" * 43, field: {}})


@pytest.mark.parametrize("status", ["cached", "generated"])
def test_successful_explanation_response(status):
    result = TripExplanationResponse(status=status, ai_explanation={"summary": "A coastal trip."})
    assert result.ai_explanation.summary == "A coastal trip."
    assert result.reason is None and result.retry_after_seconds is None


@pytest.mark.parametrize("status,reason,retry", [
    ("invalid", "context_invalid", None),
    ("unavailable", "provider_timeout", None),
    ("rate_limited", "daily_budget_exhausted", 600),
])
def test_failed_explanation_response(status, reason, retry):
    result = TripExplanationResponse(status=status, reason=reason, retry_after_seconds=retry)
    assert result.ai_explanation is None


@pytest.mark.parametrize("data", [
    {"status": "generated"},
    {"status": "cached", "ai_explanation": {"summary": "  "}},
    {"status": "generated", "ai_explanation": {"summary": "Trip"}, "reason": "provider_error"},
    {"status": "cached", "ai_explanation": {"summary": "Trip"}, "retry_after_seconds": 1},
    {"status": "unavailable", "reason": "provider_error", "ai_explanation": {"summary": "Trip"}},
    {"status": "unavailable"},
    {"status": "invalid", "reason": "provider_timeout"},
    {"status": "invalid", "reason": "context_invalid", "retry_after_seconds": 1},
    {"status": "rate_limited", "reason": "provider_rate_limited", "retry_after_seconds": -1},
    {"status": "rate_limited", "reason": "provider_rate_limited", "retry_after_seconds": True},
])
def test_inconsistent_explanation_response_rejected(data):
    with pytest.raises(ValidationError):
        TripExplanationResponse.model_validate(data)


@pytest.mark.parametrize("field", [
    "mileage_kmpl", "tank_capacity_l", "current_fuel_l", "reserve_fraction", "max_detour_minutes",
])
@pytest.mark.parametrize("value", [True, "0.5", float("inf"), float("nan")])
def test_request_must_use_real_finite_numbers(field, value):
    vehicle = dict(mileage_kmpl=10, tank_capacity_l=40, current_fuel_l=0)
    preferences = {}
    (vehicle if field in vehicle else preferences)[field] = value
    with pytest.raises(ValidationError):
        TripPlanRequest(origin="Mumbai", destination="Panaji", vehicle=vehicle, preferences=preferences)


def combined_response():
    data = valid_trip_response()
    data["fuel_analysis"]["recommended_stops"][0]["arrival_basis"] = "combined_route"
    data.update(
        validation_status="repaired", fuel_plan_status="complete", itinerary_status="selected",
        itinerary={"stops": [dict(stop_id="node/1", category="cafe", sequence=1,
                                  latitude=18, longitude=73, route_progress_km=100)]},
        combined_route_status="verified",
        combined_route=dict(verified_distance_km=550, recovery_attempts=1,
                            verified_duration_minutes=551,
                            verified_geometry=dict(type="LineString", coordinates=[[72, 19], [74, 16]]),
                            removed_stops=[dict(stop_id="node/2", name=None)],
                            fuel_assumptions=dict(initial_fuel_l=20, tank_capacity_l=40,
                                                  mileage_kmpl=15, reserve_fraction=.15, reserve_l=6,
                                                  optional_refills_included=False)),
    )
    return data


@pytest.mark.parametrize("mutation", [
    lambda p: p["fuel_analysis"]["recommended_stops"][0].update(arrival_basis="fuel_only"),
    lambda p: p.update(validation_status="invalid"),
    lambda p: p.update(validation_status="valid"),
    lambda p: p.update(fuel_plan_status="partial"),
    lambda p: p.update(fuel_plan_status="unavailable"),
    lambda p: p.update(fuel_plan_status="not_required"),
    lambda p: p.update(itinerary_status="unavailable"),
    lambda p: p["combined_route"].update(verified_geometry=None),
    lambda p: p["combined_route"].update(verified_duration_minutes=None),
    lambda p: p["combined_route"].update(verified_duration_minutes=float("inf")),
    lambda p: p["combined_route"]["verified_geometry"].update(coordinates=[[72, 19]]),
    lambda p: p.update(combined_route_status="incomplete",
                       combined_route={**p["combined_route"], "verified_distance_km": None,
                                       "removed_stops": []}),
    lambda p: p["itinerary"].update(stops=[]),
    lambda p: p["combined_route"].update(recovery_attempts=3, removed_stops=[
        dict(stop_id=str(i), name=None) for i in range(3)]),
    lambda p: p["combined_route"].update(removed_stops=[]),
    lambda p: p["combined_route"].update(recovery_attempts=2, removed_stops=[
        dict(stop_id="node/2", name=None)] * 2),
    lambda p: p["combined_route"]["removed_stops"][0].update(stop_id="node/1"),
    lambda p: p["combined_route"]["removed_stops"][0].update(stop_id="node/123"),
    lambda p: p["combined_route"]["fuel_assumptions"].update(initial_fuel_l=41),
    lambda p: p["combined_route"]["fuel_assumptions"].update(reserve_l=0),
    lambda p: p["combined_route"]["fuel_assumptions"].update(optional_refills_included=True),
])
def test_reject_contradictory_combined_response(mutation):
    data = combined_response()
    TripPlanResponse.model_validate(data)
    mutation(data)
    with pytest.raises(ValidationError):
        TripPlanResponse.model_validate(data)
