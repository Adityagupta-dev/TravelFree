import asyncio
import json
import logging
import sqlite3
from contextlib import nullcontext
from datetime import datetime, timezone

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from app.explanation_service import generate_trip_explanation
from app.explanation_store import (
    ExplanationStore, ExplanationStoreUnavailable, StoredTripExplanationContext,
)
from app.fuel import FuelMeasurementError
from app.places import OSMPlace, OverpassMalformedResponseError, OverpassUnavailableError
from app.performance import TIMING_HEADER, collect_stage_timings, measure_stage
from app.latency import TripLatencyMiddleware, timed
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
    TripExplanationRequest,
    TripExplanationResponse,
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


logger = logging.getLogger(__name__)
_configure_app_logging()

app = FastAPI(title="TravelFree API", version="0.1.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://127.0.0.1",
    ],
    allow_methods=["*"],
    allow_headers=["*"],
    allow_credentials=False,
)
app.add_middleware(TripLatencyMiddleware)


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
        with timed("trip.snapshot") as timing:
            payload.explanation_context_id = await asyncio.to_thread(
                _save_snapshot, request, payload, result.places,
            )
            timing["stored"] = payload.explanation_context_id is not None
        response.headers["Cache-Control"] = "no-store"
    if collect:
        response.headers[TIMING_HEADER] = json.dumps(
            {stage: round(seconds, 6) for stage, seconds in timings.items()},
            separators=(",", ":"), allow_nan=False,
        )
    return payload


def _open_store() -> ExplanationStore:
    store = ExplanationStore()
    if not store.initialize():
        raise ExplanationStoreUnavailable()
    return store


def _save_snapshot(
    request: TripPlanRequest, payload: TripPlanResponse, places: tuple[OSMPlace, ...],
) -> str | None:
    try:
        snapshot = StoredTripExplanationContext.from_plan(request, payload, places)
        return _open_store().store(snapshot, now=datetime.now(timezone.utc))
    except (ExplanationStoreUnavailable, OSError, sqlite3.Error, ValueError) as exc:
        # Snapshot validation and path protection can reject an otherwise usable plan.
        logger.warning("Explanation snapshot unavailable (%s)", type(exc).__name__)
        return None


def _resolve_snapshot(reference: str) -> tuple[ExplanationStore, StoredTripExplanationContext | None]:
    store = _open_store()
    return store, store.lookup(reference, now=datetime.now(timezone.utc))


@app.exception_handler(RequestValidationError)
async def validation_error(request: Request, exc: RequestValidationError):
    if request.url.path == "/api/trip/explanation":
        # FastAPI's default detail includes rejected input values.
        invalid = TripExplanationResponse(status="invalid", reason="context_invalid")
        return JSONResponse(invalid.model_dump(), status_code=422, headers={"Cache-Control": "no-store"})
    if request.url.path == "/api/trip/plan":
        # Rejected NaN/Infinity inputs cannot themselves be serialized as JSON.
        details = [{key: item[key] for key in ("loc", "msg", "type")} for item in exc.errors()]
        return JSONResponse({"detail": details}, status_code=422)
    return await request_validation_exception_handler(request, exc)


@app.post("/api/trip/explanation", response_model=TripExplanationResponse,
          responses={code: {"model": TripExplanationResponse} for code in (404, 422, 429, 503)})
async def explain_trip(request: TripExplanationRequest, response: Response) -> TripExplanationResponse:
    response.headers["Cache-Control"] = "no-store"
    try:
        with timed("trip.context_lookup") as timing:
            store, snapshot = await asyncio.to_thread(_resolve_snapshot, request.explanation_context_id)
            timing["found"] = snapshot is not None
    except (ExplanationStoreUnavailable, OSError, sqlite3.Error, ValueError):
        outcome = TripExplanationResponse(status="unavailable", reason="storage_unavailable")
    else:
        if snapshot is None:
            outcome = TripExplanationResponse(status="invalid", reason="context_unavailable")
        else:
            with timed("trip.ai") as timing:
                outcome = await generate_trip_explanation(snapshot, store)
                timing.update(outcome=outcome.status, reason=outcome.reason)
    response.status_code = {
        "cached": 200, "generated": 200, "rate_limited": 429,
        "unavailable": 503, "invalid": 404,
    }[outcome.status]
    return outcome


async def _plan_trip(request: TripPlanRequest):
    try:
        result = await run_trip_planning(request)
    except (UnsupportedLocationError, FuelMeasurementError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except RoutingUnavailableError as exc:
        raise HTTPException(status_code=503, detail="OSRM route service is unavailable.") from exc
    except RoutingMalformedResponseError as exc:
        raise HTTPException(status_code=502, detail="OSRM returned a malformed route response.") from exc
    except OverpassUnavailableError as exc:
        raise HTTPException(status_code=503, detail="Overpass service is unavailable.") from exc
    except OverpassMalformedResponseError as exc:
        raise HTTPException(status_code=502, detail="Overpass returned a malformed response.") from exc

    return result


def _build_trip_response(result) -> TripPlanResponse:
    fuel = result.fuel_calculation
    arrivals = result.combined.station_arrivals_l if result.combined.status == "verified" else {}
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
                fuel_on_arrival_l=arrivals.get(stop.station.stop_id, stop.fuel_on_arrival_l),
                arrival_basis="combined_route" if stop.station.stop_id in arrivals else "fuel_only",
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
    # Replay already evaluated arrival against reserve. Comparing a rounded
    # distance with a separately computed range can disagree at the boundary.
    if result.fuel_plan.status in {"complete", "partial", "unavailable"}:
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
            fuel_plan_status=result.fuel_plan.status,
            itinerary_status=result.itinerary_status,
            validation_status=result.validation_status,
            combined_route_status=result.combined.status,
            combined_route=result.combined.details,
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
