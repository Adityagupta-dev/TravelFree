from contextlib import closing
import sqlite3

import httpx
import pytest

from app.places import OSMPlace
from scripts import benchmark_trip_api as bench
from scripts.build_osm_database import populate_database

GEOMETRY = {"type": "LineString", "coordinates": [[72.88, 19.07], [73.08, 19.27]]}
STATION = OSMPlace("node/1", "node", 1, "Test pump", "fuel", 19.17, 72.98,
                   {"amenity": "fuel", "name": "Test pump"})


def database(tmp_path):
    path = tmp_path / "places.sqlite"
    with closing(sqlite3.connect(path, isolation_level=None)) as connection:
        populate_database(connection, [STATION], "synthetic", (72, 18, 74, 20))
    return path


def payload():
    station = {"stop_id": "node/1", "name": "Test pump", "category": "fuel",
               "latitude": 19.17, "longitude": 72.98}
    return {
        "route": {"distance_km": 50, "duration_minutes": 60, "geometry": GEOMETRY},
        "places_discovery_status": "available", "places": [station],
        "fuel_analysis": {"safe_range_km": 40, "estimated_fuel_required_l": 2.5,
                          "additional_fuel_required_l": 1, "warnings": ["fuel warning"],
                          "recommended_stops": [{
                              "station": station, "stop_kind": "required", "route_progress_km": 20,
                              "detour_distance_km": -0.5, "detour_duration_seconds": 10,
                              "fuel_on_arrival_l": 8, "refill_assumption": "Full tank",
                              "reason": "Reserve",
                          }]},
        "warnings": ["plan warning"],
    }


def test_response_summary_and_snapshot_match(tmp_path):
    result, summary = bench.response_summary(payload())
    assert summary["places_by_category"] == {
        "fuel": 1, "restaurant": 0, "cafe": 0, "viewpoint": 0,
        "historical_attraction": 0, "natural_attraction": 0, "tourist_attraction": 0,
    }
    assert summary["fuel_stop_recommendations"][0]["detour_distance_km"] == -0.5
    assert summary["warnings"] == ["plan warning"]
    assert bench.check_local_snapshot(result, database(tmp_path))["matches"]


def test_snapshot_mismatch_and_unavailable_are_not_confirmed(tmp_path):
    path = database(tmp_path)
    data = payload()
    data["places"] = []
    result, _ = bench.response_summary(data)
    assert not bench.check_local_snapshot(result, path)["matches"]
    data["places_discovery_status"] = "unavailable"
    result, _ = bench.response_summary(data)
    assert bench.check_local_snapshot(result, path)["reason"] == "discovery_unavailable"


def test_latency_statistics():
    assert bench.latency_summary([4, 1, 3, 2]) == {
        "count": 4, "median_ms": 2.5, "min_ms": 1, "max_ms": 4,
    }
    for values in ([], [-1], [float("nan")], [float("inf")]):
        with pytest.raises(ValueError):
            bench.latency_summary(values)


def test_ten_sequential_posts_and_http_timing(tmp_path):
    path = database(tmp_path)
    requests = []

    def respond(request):
        requests.append(request)
        assert request.method == "POST" and request.url.path == "/api/trip/plan"
        return httpx.Response(200, json=payload())

    ticks = iter(value for i in range(10) for value in (i * 2.0, i * 2.0 + 0.25))
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        report = bench.run_benchmark(client, "http://test", path, managed=True, clock=lambda: next(ticks))
    assert len(requests) == 10
    assert report["passed"]
    assert report["local_source"] == "controlled_server_local_only_and_snapshot_matched"
    assert report["http_latency_all_attempts"] == {
        "count": 10, "median_ms": 250, "min_ms": 250, "max_ms": 250,
    }
    assert all(r["http_status"] == 200 for r in report["requests"])
    assert "Internal server stages" in report["timing_scope"]
    assert report["internal_stage_latency_ms"] == {}


def test_failures_are_reported_without_retry(tmp_path):
    path = database(tmp_path)
    calls = []

    def respond(request):
        calls.append(request)
        if len(calls) == 1:
            raise httpx.ConnectError("offline", request=request)
        if len(calls) == 2:
            return httpx.Response(503)
        return httpx.Response(200, content=b"invalid JSON")

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        report = bench.run_benchmark(client, "http://test", path)
    assert len(calls) == 10
    assert not report["passed"] and report["local_source"] == "unconfirmed"
    assert report["requests"][0]["error"] == "ConnectError"
    assert report["requests"][1]["http_status"] == 503
    assert report["requests"][2]["error"].startswith("Response or local verification failed")


@pytest.mark.parametrize("url", ["file:///tmp", "http://user:pass@localhost", "http://localhost/path",
                                 "http://localhost?token=x", "http://localhost:99999"])
def test_invalid_base_urls(url):
    with pytest.raises(ValueError):
        bench.validate_base_url(url)


def test_existing_server_does_not_claim_source_proven(tmp_path):
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, json=payload()))) as client:
        report = bench.run_benchmark(client, "http://test", database(tmp_path))
    assert report["passed"]
    assert report["local_source"] == "snapshot_matched_server_source_not_proven"
