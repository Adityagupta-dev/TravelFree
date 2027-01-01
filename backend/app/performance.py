"""Opt-in, request-local stage timings. Values contain durations only."""

from contextlib import contextmanager
from contextvars import ContextVar
from time import perf_counter

TIMING_HEADER = "X-TravelFree-Stage-Timings"
STAGES = (
    "original_route_retrieval", "sqlite_bbox_query", "corridor_filtering",
    "osrm_table_request", "fuel_candidate_preparation", "fuel_planner_execution",
    "combined_route_assessment", "response_construction",
    "response_place_selection", "response_selection_route_projection",
    "response_selection_point_projection",
    "response_selection_progress", "response_selection_sort", "response_stop_models",
    "response_place_models", "response_model_assembly",
)
_current: ContextVar[dict[str, float] | None] = ContextVar("stage_timings", default=None)


@contextmanager
def collect_stage_timings():
    """Collect durations for this context, including work in asyncio.to_thread."""
    timings: dict[str, float] = {}
    token = _current.set(timings)
    try:
        yield timings
    finally:
        _current.reset(token)


@contextmanager
def measure_stage(stage: str):
    """Accumulate elapsed seconds when collection is enabled."""
    if stage not in STAGES:
        raise ValueError("Unknown performance stage")
    timings = _current.get()
    if timings is None:
        yield
        return
    started = perf_counter()
    try:
        yield
    finally:
        timings[stage] = timings.get(stage, 0.0) + (perf_counter() - started)
