import asyncio
from contextlib import closing
import json
import sqlite3

import httpx
import pytest

from app import main, trip_planning
from app.performance import STAGES, TIMING_HEADER, collect_stage_timings, measure_stage
from app.places import OSMPlace
from scripts.benchmark_trip_api import parse_stage_timings, stage_summary
from scripts.build_osm_database import populate_database


def test_collection_accumulates_and_records_exceptions():
    with collect_stage_timings() as timings:
        with measure_stage("sqlite_bbox_query"):
            pass
        first = timings["sqlite_bbox_query"]
        with pytest.raises(RuntimeError):
            with measure_stage("sqlite_bbox_query"):
                raise RuntimeError("test")
        assert timings["sqlite_bbox_query"] >= first
    with measure_stage("corridor_filtering"):
        pass
    assert "corridor_filtering" not in timings


@pytest.mark.asyncio
async def test_collection_is_request_local_and_propagates_to_threads():
    def work():
        with measure_stage("sqlite_bbox_query"):
            pass

    async def run(stage):
        with collect_stage_timings() as timings:
            if stage:
                await asyncio.to_thread(work)
            else:
                with measure_stage("osrm_table_request"):
                    await asyncio.sleep(0)
            return dict(timings)

    first, second = await asyncio.gather(run(True), run(False))
    assert set(first) == {"sqlite_bbox_query"}
    assert set(second) == {"osrm_table_request"}


@pytest.mark.asyncio
async def test_endpoint_opt_in_reports_real_stages_without_changing_body(tmp_path, monkeypatch):
    monkeypatch.setenv("TRAVELFREE_EXPLANATION_CACHE", str(tmp_path / "contexts.sqlite"))
    monkeypatch.setenv("TRAVELFREE_LLM_ENABLED", "false")
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    geometry = {"type": "LineString", "coordinates": [[72.88, 19.07], [73.08, 19.27]]}
    route = {"geometry": geometry, "distance_km": 35, "duration_minutes": 60,
             "duration_seconds": 3600}
    station = OSMPlace("node/1", "node", 1, "Pump", "fuel", 19.17, 72.98,
                       {"amenity": "fuel", "name": "Pump"})
    path = tmp_path / "places.sqlite"
    with closing(sqlite3.connect(path, isolation_level=None)) as connection:
        populate_database(connection, [station], "synthetic", (72, 18, 74, 20))
    monkeypatch.setenv("TRAVELFREE_OSM_DATABASE", str(path))
    monkeypatch.setenv("TRAVELFREE_OVERPASS_FALLBACK", "false")

    async def get_route(*args):
        return route

    async def get_table(*args):
        return None

    monkeypatch.setattr(trip_planning, "get_route", get_route)
    monkeypatch.setattr(trip_planning, "get_route_table", get_table)
    body = {"origin": "Mumbai", "destination": "Panaji", "vehicle": {
        "mileage_kmpl": 15, "tank_capacity_l": 45, "current_fuel_l": 20}}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test") as client:
        plain = await client.post("/api/trip/plan", json=body)
        measured = await client.post("/api/trip/plan", json=body, headers={TIMING_HEADER: "1"})
    assert plain.status_code == measured.status_code == 200
    first, second = plain.json(), measured.json()
    first_id, second_id = first.pop("explanation_context_id"), second.pop("explanation_context_id")
    assert first_id and second_id and first_id != second_id
    assert first == second
    assert TIMING_HEADER not in plain.headers
    timings = json.loads(measured.headers[TIMING_HEADER])
    assert set(timings) == set(STAGES) - {
        "response_selection_route_projection", "response_selection_point_projection",
        "response_selection_progress", "response_selection_sort",
    }
    assert all(value >= 0 for value in timings.values())


def test_response_selection_substages_only_run_for_large_lists():
    from app.trip_planning import select_places_for_response

    geometry = {"type": "LineString", "coordinates": [[72.88, 19.07], [73.08, 19.27]]}
    places = [OSMPlace(f"node/{i}", "node", i, None, "cafe", 19.1, 72.9 + i / 10000, {})
              for i in range(1, 5)]
    with collect_stage_timings() as timings:
        selected = select_places_for_response(places, geometry, limit=2)
    assert len(selected) == 2
    assert set(timings) == {
        "response_selection_route_projection", "response_selection_point_projection",
        "response_selection_progress", "response_selection_sort",
    }


def test_benchmark_timing_reporting():
    timings = parse_stage_timings('{"sqlite_bbox_query":0.002}')
    assert stage_summary([{"stage_timings_seconds": timings},
                          {"stage_timings_seconds": {"sqlite_bbox_query": 0.004}},
                          {"stage_timings_seconds": None}]) == {
        "sqlite_bbox_query": {"count": 2, "median_ms": 3, "min_ms": 2, "max_ms": 4}}
    assert parse_stage_timings(None) is None


@pytest.mark.parametrize("header", ['[]', '{"unknown":1}', '{"sqlite_bbox_query":true}',
                                    '{"sqlite_bbox_query":-1}', '{"sqlite_bbox_query":NaN}'])
def test_invalid_timing_headers_rejected(header):
    with pytest.raises(ValueError):
        parse_stage_timings(header)
