"""Small, provider-neutral graph for explanations of deterministic trip data."""

from __future__ import annotations

import json
import re
from typing import Protocol, TypedDict

import httpx
from langchain_google_genai.chat_models import GoogleGenerativeAIError
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.schemas import (
    FuelStopResult,
    ItineraryResult,
    NonNegativeNumber,
    StopExplanation,
    TripExplanationResult,
)


class TripExplanationContext(BaseModel):
    """Read-only trip facts supplied to the explanation graph."""

    origin: str
    destination: str
    route_distance_km: NonNegativeNumber
    route_duration_minutes: NonNegativeNumber
    itinerary: ItineraryResult
    fuel_stops: list[FuelStopResult] = Field(default_factory=list)
    planning_warnings: list[str] = Field(default_factory=list)


class ExplanationDraft(BaseModel):
    """Structured shape expected from an injected model."""

    model_config = ConfigDict(extra="forbid")

    summary: str = Field(min_length=1)
    stop_explanations: list[StopExplanation] = Field(default_factory=list)


class ExplanationModel(Protocol):
    """Minimal async interface implemented by a structured-output model or fake."""

    async def ainvoke(self, prompt: str) -> object: ...


class ExplanationProviderError(Exception):
    """A failure raised while invoking the optional explanation model."""


class ExplanationValidationError(ValueError):
    """A draft that violates explanation-specific reference rules."""


class ItineraryGraphState(TypedDict, total=False):
    """Values passed from one graph node to the next."""

    context: TripExplanationContext
    prepared_context: TripExplanationContext
    draft: ExplanationDraft
    result: TripExplanationResult


class _GraphInput(BaseModel):
    """Validate the required initial state key before graph execution."""

    context: TripExplanationContext


def prepare_context(state: ItineraryGraphState) -> dict[str, TripExplanationContext]:
    """Validate the supplied trip facts before they are shown to a model."""
    graph_input = _GraphInput.model_validate(state)
    return {"prepared_context": graph_input.context}


async def generate_explanation(
    state: ItineraryGraphState, model: ExplanationModel
) -> dict[str, ExplanationDraft]:
    """Ask the injected model for prose only, never new trip calculations."""
    context = state["prepared_context"]
    context_json = json.dumps(context.model_dump(mode="json"), ensure_ascii=False)
    prompt = (
        "You are a concise, practical road-trip planning companion. Write a natural, "
        "traveller-focused summary and useful stop explanations; avoid repeating the "
        "same point in different words. Use only facts in the supplied context.\n"
        "Interpret rather than recite: explain why a fuel stop is required or optional "
        "using its supplied stop kind and reason; say why a place may interest a "
        "traveller based only on its supplied name and category; and call attention "
        "to a detour only when the supplied data or warning makes it relevant. Briefly "
        "surface relevant supplied planning warnings.\n"
        "The frontend already displays exact route, fuel, progress and detour values. "
        "Do not repeat, calculate, round or convert any measurements. Do not include "
        "digits or numeric values in the summary or explanation text. Keep stop IDs "
        "only in the structured stop_id fields. Do not change stop selection or order.\n"
        "Ground every descriptive claim in one of two evidence levels. First, "
        "explicit non-empty metadata values may support only the fact they state; "
        "use historic, tourism, cuisine, leisure and natural tags only when supplied. "
        "For example, historic=fort supports saying the OSM record is classified as "
        "a fort, but supplies no specific historical facts. Second, the category "
        "supports only a neutral description of the stop type. Do not infer facts "
        "absent from metadata or category. A cafe or restaurant "
        "category does not establish cuisine, food quality or amenities. A viewpoint "
        "category does not establish scenic quality or a particular view.\n"
        "Do not claim convenience, roadside access, popularity, quality, opening "
        "hours or facilities unless the supplied input explicitly supports that "
        "claim. Do not call a detour minimal or small when its measured detour fields "
        "are missing; when measurements exist, make that characterization only if "
        "their supplied values clearly support it. If evidence is sparse, use a "
        "short neutral explanation or omit the claim. Never invent amenities, "
        "historical facts, accessibility, conditions, attraction features or other "
        "unsupported details. "
        "Do not infer facts from a category alone; if the supplied context is not "
        "enough to explain something, leave it out. Return only the requested "
        "structured explanation.\n\n"
        f"Trip context JSON:\n{context_json}"
    )
    try:
        response = await model.ainvoke(prompt)
    except ValidationError as exc:
        # Structured-output parsers use Pydantic validation for malformed output.
        raise ExplanationValidationError(
            "Explanation model returned invalid structured output."
        ) from exc
    except (GoogleGenerativeAIError, httpx.HTTPError, TimeoutError, ConnectionError) as exc:
        # This boundary is only the injected model call; graph code stays visible.
        raise ExplanationProviderError("Explanation model invocation failed.") from exc
    try:
        draft = ExplanationDraft.model_validate(response)
    except ValidationError as exc:
        raise ExplanationValidationError(
            "Explanation model returned invalid structured output."
        ) from exc
    return {"draft": draft}


_STOP_ID_PATTERN = re.compile(r"\b(?:node|way|relation)/\d+\b")


def validate_explanation(
    state: ItineraryGraphState,
) -> dict[str, TripExplanationResult]:
    """Reject unknown stop IDs and return a structured, validated result."""
    context = state["prepared_context"]
    draft = state["draft"]

    allowed_ids = {
        stop.stop_id for stop in context.itinerary.stops
    } | {
        stop.station.stop_id for stop in context.fuel_stops
    }
    explicit_ids = [item.stop_id for item in draft.stop_explanations]
    if len(explicit_ids) != len(set(explicit_ids)):
        raise ExplanationValidationError("Explanation contains duplicate stop IDs.")

    text = "\n".join(
        [draft.summary, *(item.explanation for item in draft.stop_explanations)]
    )
    mentioned_ids = _STOP_ID_PATTERN.findall(text)
    prose_without_ids = _STOP_ID_PATTERN.sub("", text)
    if re.search(r"\d", prose_without_ids):
        raise ExplanationValidationError(
            "Explanation text must not include numeric measurements or values."
        )
    referenced_ids = list(dict.fromkeys([*explicit_ids, *mentioned_ids]))
    unknown_ids = sorted(set(referenced_ids) - allowed_ids)
    if unknown_ids:
        raise ExplanationValidationError(
            "Explanation references stop IDs not supplied in the trip context: "
            + ", ".join(unknown_ids)
        )

    return {
        "result": TripExplanationResult(
            summary=draft.summary,
            stop_explanations=draft.stop_explanations,
            referenced_stop_ids=referenced_ids,
        )
    }


def build_itinerary_explanation_graph(model: ExplanationModel):
    """Compile the three-node graph with a caller-supplied model implementation."""
    from langgraph.graph import END, START, StateGraph

    async def generate_node(state: ItineraryGraphState):
        return await generate_explanation(state, model)

    graph = StateGraph(ItineraryGraphState)
    graph.add_node("prepare_context", prepare_context)
    graph.add_node("generate_explanation", generate_node)
    graph.add_node("validate_explanation", validate_explanation)
    graph.add_edge(START, "prepare_context")
    graph.add_edge("prepare_context", "generate_explanation")
    graph.add_edge("generate_explanation", "validate_explanation")
    graph.add_edge("validate_explanation", END)
    return graph.compile()
