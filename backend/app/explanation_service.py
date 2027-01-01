"""On-demand explanation of a server-owned plan. No routing or plan mutations."""

import asyncio
from collections.abc import Awaitable, Callable, Sequence
import logging
import sys
from contextlib import ExitStack

import httpx
from pydantic import ValidationError

from app.enrichment import PlaceEnrichment
from app.explanation_store import (
    ExplanationInputs, ExplanationStore, ExplanationStoreUnavailable, GenerationDecision,
    StoredTripExplanationContext,
)
from app.itinerary_graph import (
    ExplanationModel, ExplanationProviderError, ExplanationValidationError, ProviderAPIError,
    ProviderConfigurationError,
    build_itinerary_explanation_graph,
)
from app.latency import count, timed
from app.llm_provider import _llm_enabled, get_explanation_model
from app.place_enrichment_service import enrich_selected_places
from app.places import OSMPlace
from app.schemas import TripExplanationResponse, TripExplanationResult

logger = logging.getLogger(__name__)
Enrich = Callable[[Sequence[OSMPlace], httpx.AsyncClient], Awaitable[dict[str, PlaceEnrichment]]]


async def _prepare_inputs(snapshot: StoredTripExplanationContext, enrich: Enrich) -> ExplanationInputs:
    places = [place.to_osm_place() for place in snapshot.selected_places if place.wikidata_id]
    count("eligible_stops", len(places))
    if not places:
        return ExplanationInputs.from_snapshot(snapshot)
    try:
        with timed("trip.ai.client_setup"):
            client = httpx.AsyncClient()
    except OSError:
        # Keep the deterministic facts usable, without caching degraded output.
        records = {p.stop_id: PlaceEnrichment(stop_id=p.stop_id, status="unavailable") for p in places}
    else:
        with ExitStack() as timers:
            async with client:
                try:
                    with timed("trip.ai.batch") as batch:
                        records = await enrich(places, client)
                        batch["unavailable"] = sum(r.status == "unavailable" for r in records.values())
                finally:
                    timers.enter_context(timed("trip.ai.client_close", pending_error=sys.exc_info()[1]))
    return ExplanationInputs.from_snapshot(snapshot, records)


def _provider_failure(error: ExplanationProviderError) -> TripExplanationResponse:
    if isinstance(error, ProviderConfigurationError):
        reason = "invalid_model" if error.invalid_model else "provider_not_configured"
        return TripExplanationResponse(status="unavailable", reason=reason)
    cause = error.__cause__
    if isinstance(cause, (TimeoutError, httpx.TimeoutException)):
        return TripExplanationResponse(status="unavailable", reason="provider_timeout")
    api_error = cause if isinstance(cause, ProviderAPIError) else getattr(cause, "__cause__", None)
    if isinstance(api_error, ProviderAPIError):
        if api_error.code == 429:
            return TripExplanationResponse(status="rate_limited", reason="provider_rate_limited")
        reason = {
            None: "invalid_provider_response", 401: "provider_authentication",
            403: "provider_authentication", 404: "invalid_model",
            408: "provider_timeout", 504: "provider_timeout",
        }.get(api_error.code, "provider_error")
        return TripExplanationResponse(status="unavailable", reason=reason)
    return TripExplanationResponse(status="unavailable", reason="provider_error")


async def _cleanup(store: ExplanationStore, pending: asyncio.Task[GenerationDecision]) -> None:
    # Cancelling to_thread does not stop SQLite. Collect even a late reservation
    # before releasing, and never remove another worker's lease.
    try:
        decision = await pending
    except ExplanationStoreUnavailable:
        return  # The reservation transaction failed, so there is no lease.
    if decision.lease is not None:
        try:
            await asyncio.to_thread(store.release_lease, decision.lease)
        except ExplanationStoreUnavailable:
            logger.warning("Explanation storage unavailable during lease cleanup")


async def _generate(
    store: ExplanationStore, inputs: ExplanationInputs, model: ExplanationModel,
) -> TripExplanationResponse:
    graph = build_itinerary_explanation_graph(model)
    context = inputs.graph_context()
    pending = asyncio.create_task(asyncio.to_thread(store.reserve_generation, inputs))
    completed = False
    try:
        with timed("trip.ai.reservation") as timing:
            decision = await asyncio.shield(pending)
            timing["outcome"] = decision.status
        completed = decision.lease is None
        if decision.status == "cached":
            return TripExplanationResponse(status="cached", ai_explanation=decision.result)
        if decision.status == "exhausted":
            return TripExplanationResponse(status="rate_limited", reason="daily_budget_exhausted")
        if decision.status == "in_progress":
            return TripExplanationResponse(status="unavailable", reason="generation_in_progress")
        if decision.status != "reserved" or decision.lease is None:
            raise RuntimeError("Invalid generation reservation")

        with timed("trip.ai.graph"):
            state = await graph.ainvoke({"context": context})
        try:
            result = TripExplanationResult.model_validate(state["result"])
            write = asyncio.create_task(
                asyncio.to_thread(store.publish_explanation, inputs, decision.lease, result)
            )
            try:
                with timed("trip.ai.publication") as timing:
                    publication = await asyncio.shield(write)
                    timing["outcome"] = publication
            except asyncio.CancelledError:
                # A SQLite commit may already be underway. Let it settle before cleanup.
                try:
                    await write
                except (ExplanationStoreUnavailable, ExplanationValidationError, ValidationError):
                    pass
                raise
        except ValidationError as exc:
            raise ExplanationValidationError("Invalid explanation result") from exc
        if publication == "lease_lost":
            return TripExplanationResponse(status="unavailable", reason="generation_lease_lost")
        completed = True  # Publication already released the lease in the same transaction.
        return TripExplanationResponse(status="generated", ai_explanation=result)
    finally:
        if not completed:
            cleanup = asyncio.create_task(_cleanup(store, pending))
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                await cleanup
                raise


async def generate_trip_explanation(
    snapshot: StoredTripExplanationContext,
    store: ExplanationStore,
    *,
    model_factory: Callable[[], ExplanationModel | None] = get_explanation_model,
    enrich: Enrich = enrich_selected_places,
) -> TripExplanationResponse:
    """Use an initialized store and a trusted snapshot obtained by the caller."""
    if not isinstance(snapshot, StoredTripExplanationContext):
        raise TypeError("Expected a stored trip explanation context")
    try:
        enabled = _llm_enabled()
    except ValueError:
        return TripExplanationResponse(status="unavailable", reason="provider_not_configured")
    if not enabled:
        return TripExplanationResponse(status="unavailable", reason="disabled")

    # Detach mutable data and revalidate before any external I/O.
    snapshot = StoredTripExplanationContext.model_validate(
        snapshot.model_dump(warnings="error"), strict=True, extra="forbid",
    )
    inputs = await _prepare_inputs(snapshot, enrich)
    try:
        with timed("trip.ai.cache_lookup") as timing:
            cached = await asyncio.to_thread(store.lookup_explanation, inputs)
            timing["hit"] = cached is not None
        if cached is not None:
            return TripExplanationResponse(status="cached", ai_explanation=cached)

        # Local construction precedes the debit. Only the reserved branch calls ainvoke.
        with timed("trip.ai.model_setup"):
            model = model_factory()
        if model is None:
            return TripExplanationResponse(status="unavailable", reason="provider_not_configured")
        return await _generate(store, inputs, model)
    except ExplanationStoreUnavailable:
        return TripExplanationResponse(status="unavailable", reason="storage_unavailable")
    except ExplanationProviderError as exc:
        return _provider_failure(exc)
    except ExplanationValidationError:
        return TripExplanationResponse(status="unavailable", reason="invalid_model_output")
