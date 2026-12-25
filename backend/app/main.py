import logging
import json
from contextlib import nullcontext

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware

from app.places import OverpassMalformedResponseError, OverpassUnavailableError
from app.performance import TIMING_HEADER, collect_stage_timings, measure_stage
from app.routing import (
    RoutingMalformedResponseError,
    RoutingUnavailableError,
    UnsupportedLocationError,
)
from app.schemas import (
    FuelAnalysis,
    FuelStopResult,
    PlaceResult,
    RouteResult,
    TripPlanRequest,
    TripPlanResponse,
)
from app.trip_planning import plan_trip as run_trip_planning
from app.trip_planning import select_places_for_response


def _configure_app_logging() -> None:
    """Send app package INFO logs to stderr exactly once, alongside Uvicorn."""
    app_logger = logging.getLogger("app")
    app_logger.setLevel(logging.INFO)
    app_logger.propagate = False
    if not app_logger.handlers:
        handler = logging.StreamHandler()
        handler.setLevel(logging.INFO)
        handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
        app_logger.addHandler(handler)


_configure_app_logging()

app = FastAPI(title="TravelFree API", version="0.1.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
    "http://localhost:5173",
    "http://127.0.0.1:5173",],
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type"],
    allow_credentials=False,
)


@app.get("/api/health")
async def health():
    return {"status": "ok", "application": "TravelFree API"}


@app.post("/api/trip/plan", response_model=TripPlanResponse)
async def plan_trip(request: TripPlanRequest, http_request: Request, response: Response):
    collect = http_request.headers.get(TIMING_HEADER) == "1"
    with collect_stage_timings() if collect else nullcontext({}) as timings:
        result = await _plan_trip(request)
        with measure_stage("response_construction"):
            payload = _build_trip_response(result)
    if collect:
        response.headers[TIMING_HEADER] = json.dumps(
            {stage: round(seconds, 6) for stage, seconds in timings.items()},
            separators=(",", ":"), allow_nan=False,
        )
    return payload


async def _plan_trip(request: TripPlanRequest):
    try:
        result = await run_trip_planning(request)
    except UnsupportedLocationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except RoutingUnavailableError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except RoutingMalformedResponseError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except OverpassUnavailableError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except OverpassMalformedResponseError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    return result


def _build_trip_response(result) -> TripPlanResponse:
    fuel = result.fuel_calculation
    with measure_stage("response_stop_models"):
        recommendations = [
            FuelStopResult(
                station=PlaceResult(
                    stop_id=stop.station.stop_id,
                    name=stop.station.name,
                    category=stop.station.category,
                    latitude=stop.station.latitude,
                    longitude=stop.station.longitude,
                ),
                stop_kind=stop.stop_kind,
                route_progress_km=stop.route_progress_km,
                detour_distance_km=stop.detour_distance_km,
                detour_duration_seconds=stop.detour_duration_seconds,
                fuel_on_arrival_l=stop.fuel_on_arrival_l,
                refill_assumption=stop.refill_assumption,
                reason=stop.reason,
            )
            for stop in result.fuel_plan.recommendations
        ]
    with measure_stage("response_place_selection"):
        places = select_places_for_response(result.places, result.route["geometry"])
    with measure_stage("response_place_models"):
        response_places = [
            PlaceResult(
                stop_id=place.stop_id,
                name=place.name,
                category=place.category,
                latitude=place.latitude,
                longitude=place.longitude,
            )
            for place in places
        ]

    fuel_warnings = []
    if result.route["distance_km"] > fuel.safe_range_km:
        fuel_warnings.append(
            "The destination route exceeds safe range on current fuel while preserving reserve."
        )
    warnings = [
        "Fuel figures are estimates; actual mileage varies with conditions.",
        *result.fuel_plan.warnings,
        *result.warnings,
    ]
    with measure_stage("response_model_assembly"):
        return TripPlanResponse(
            places_discovery_status=result.places_discovery_status,
            route=RouteResult(
                distance_km=result.route["distance_km"],
                duration_minutes=result.route["duration_minutes"],
                geometry=result.route["geometry"],
            ),
            fuel_analysis=FuelAnalysis(
                safe_range_km=fuel.safe_range_km,
                estimated_fuel_required_l=fuel.estimated_fuel_required_l,
                additional_fuel_required_l=fuel.additional_fuel_required_l,
                recommended_stops=recommendations,
                warnings=fuel_warnings,
            ),
            places=response_places,
            itinerary=result.itinerary,
            warnings=warnings,
        )
