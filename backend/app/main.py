import logging
import json
import sys
from contextlib import ExitStack, nullcontext

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from httpx import AsyncClient
from pydantic import ValidationError

from app.places import OSMPlace, OverpassMalformedResponseError, OverpassUnavailableError
from app.place_enrichment_service import _has_wikidata_reference, enrich_selected_places
from app.performance import TIMING_HEADER, collect_stage_timings, measure_stage
from app.latency import TripLatencyMiddleware, count, timed
from app.itinerary_graph import (
    ExplanationProviderError,
    ExplanationValidationError,
    TripExplanationContext,
    build_itinerary_explanation_graph,
)
from app.llm_provider import get_explanation_model, is_explanation_configured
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
    TripExplanationResult,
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
        with timed("trip.ai") as timing:
            payload = await _add_optional_ai_explanation(request, payload, result.places)
            timing["has_explanation"] = payload.ai_explanation is not None
    if collect:
        response.headers[TIMING_HEADER] = json.dumps(
            {stage: round(seconds, 6) for stage, seconds in timings.items()},
            separators=(",", ":"), allow_nan=False,
        )
    return payload


async def _add_optional_ai_explanation(
    request: TripPlanRequest,
    response_payload: TripPlanResponse,
    places: tuple[OSMPlace, ...],
) -> TripPlanResponse:
    """Add advisory prose while keeping deterministic response data intact."""
    if not is_explanation_configured():
        return response_payload

    try:
        with timed("trip.ai.model_setup"):
            model = get_explanation_model()
    except ExplanationProviderError as exc:
        logger.warning("Optional AI setup failed; deterministic response retained (%s).", type(exc).__name__)
        return response_payload
    if model is None:
        return response_payload

    by_id: dict[str, OSMPlace] = {}
    for place in places:
        by_id.setdefault(place.stop_id, place)
    selected = []
    seen = set()
    for stop in response_payload.itinerary.stops:
        place = by_id.get(stop.stop_id)
        if place is not None and stop.stop_id not in seen and _has_wikidata_reference(place):
            selected.append(place)
            seen.add(stop.stop_id)

    count("eligible_stops", len(selected))
    enrichments = {}
    if selected:
        # This batch owns the client. The service initializes the cache and
        # leaves the client open for its caller to close.
        try:
            with timed("trip.ai.client_setup"):
                client = AsyncClient()
        except OSError as exc:
            logger.warning("Wikidata client initialization failed (%s).", type(exc).__name__)
        else:
            with ExitStack() as timers:
                async with client:
                    try:
                        with timed("trip.ai.batch") as batch:
                            enrichments = await enrich_selected_places(selected, client)
                            batch["unavailable"] = sum(
                                record.status == "unavailable" for record in enrichments.values()
                            )
                    finally:
                        # Start immediately before __aexit__, including on cancellation.
                        timers.enter_context(timed("trip.ai.client_close", pending_error=sys.exc_info()[1]))

    context = TripExplanationContext(
        origin=request.origin,
        destination=request.destination,
        route_distance_km=response_payload.route.distance_km,
        route_duration_minutes=response_payload.route.duration_minutes,
        itinerary=response_payload.itinerary,
        fuel_stops=response_payload.fuel_analysis.recommended_stops,
        planning_warnings=[
            *response_payload.warnings,
            *response_payload.fuel_analysis.warnings,
        ],
        place_enrichments=enrichments,
    )
    graph = build_itinerary_explanation_graph(model)
    try:
        with timed("trip.ai.graph"):
            state = await graph.ainvoke({"context": context})
        try:
            explanation = TripExplanationResult.model_validate(state["result"])
        except ValidationError as exc:
            # Only this Pydantic result boundary is expected model validation.
            raise ExplanationValidationError(
                "Explanation graph returned invalid structured output."
            ) from exc
        return response_payload.model_copy(update={"ai_explanation": explanation})
    except (ExplanationProviderError, ExplanationValidationError) as exc:
        # Provider exception text can include sensitive request details; only log its type.
        logger.warning(
            "Optional AI explanation failed; deterministic response retained "
            "(error_type=%s).",
            type(exc).__name__,
        )
        return response_payload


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
