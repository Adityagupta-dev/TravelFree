"""Benchmark ten sequential HTTP trip plans against a local SQLite snapshot."""

import argparse
from collections import Counter
from contextlib import closing, contextmanager
import json
import math
import os
from pathlib import Path
import socket
import sqlite3
from statistics import median
import subprocess
import sys
from time import perf_counter, sleep
from urllib.parse import urlsplit

import httpx

from app.local_places import open_database, read_extract_bounds
from app.performance import STAGES, TIMING_HEADER
from app.place_discovery import DATABASE_ENV, FALLBACK_ENV, discover_local_places
from app.schemas import PlaceResult, TripPlanResponse
from app.trip_planning import select_places_for_response

REQUEST_COUNT = 10
CATEGORIES = (
    "fuel", "restaurant", "cafe", "viewpoint", "historical_attraction",
    "natural_attraction", "tourist_attraction",
)
REQUEST = {
    "origin": "Mumbai",
    "destination": "Panaji",
    "vehicle": {"type": "car", "fuel_type": "petrol", "mileage_kmpl": 15,
                "tank_capacity_l": 45, "current_fuel_l": 20},
}


def response_summary(payload: dict) -> tuple[TripPlanResponse, dict]:
    """Validate the API contract and retain only benchmark-relevant fields."""
    result = TripPlanResponse.model_validate(payload)
    counts = Counter(place.category for place in result.places)
    return result, {
        "places_discovery_status": result.places_discovery_status,
        "returned_places": len(result.places),
        "places_by_category": {category: counts[category] for category in CATEGORIES},
        "fuel_stop_recommendations": [stop.model_dump(mode="json") for stop in result.fuel_analysis.recommended_stops],
        "warnings": result.warnings,
        "fuel_warnings": result.fuel_analysis.warnings,
    }


def latency_summary(milliseconds: list[float]) -> dict:
    if not milliseconds or any(not math.isfinite(v) or v < 0 for v in milliseconds):
        raise ValueError("Latencies must be a non-empty list of finite non-negative values")
    return {"count": len(milliseconds), "median_ms": round(median(milliseconds), 3),
            "min_ms": round(min(milliseconds), 3), "max_ms": round(max(milliseconds), 3)}


def parse_stage_timings(header: str | None) -> dict[str, float] | None:
    """Accept only known, finite non-negative server durations in seconds."""
    if header is None:
        return None
    data = json.loads(header)
    if not isinstance(data, dict) or any(
        stage not in STAGES or isinstance(value, bool) or not isinstance(value, (int, float))
        or not math.isfinite(value) or value < 0 for stage, value in data.items()
    ):
        raise ValueError("Invalid stage timing header")
    return data


def stage_summary(records: list[dict]) -> dict:
    """Summarize observed server stages, leaving unobserved stages absent."""
    summary = {}
    for stage in STAGES:
        values = [r["stage_timings_seconds"][stage] * 1000 for r in records
                  if r.get("stage_timings_seconds") and stage in r["stage_timings_seconds"]]
        if values:
            summary[stage] = latency_summary(values)
    return summary


def check_local_snapshot(result: TripPlanResponse, database: Path) -> dict:
    """Compare public places with the configured snapshot for the returned route."""
    if result.places_discovery_status != "available":
        return {"matches": False, "reason": "discovery_unavailable"}
    local = discover_local_places(result.route.geometry, database)
    if local.status not in {"covered_with_results", "covered_empty"}:
        return {"matches": False, "reason": local.reason or local.status}
    expected = select_places_for_response(local.places, result.route.geometry)
    expected_by_id = {
        p.stop_id: PlaceResult(stop_id=p.stop_id, name=p.name, category=p.category,
                               latitude=p.latitude, longitude=p.longitude) for p in expected
    }
    actual_by_id = {p.stop_id: p for p in result.places}
    matches = len(actual_by_id) == len(result.places) and actual_by_id == expected_by_id
    return {"matches": matches, "local_status": local.status,
            "reason": None if matches else "returned_places_differ"}


def run_benchmark(client: httpx.Client, base_url: str, database: Path, managed: bool = False,
                  clock=perf_counter) -> dict:
    """Time HTTP through body download; parse and compare locally after stopping the clock."""
    records = []
    for number in range(1, REQUEST_COUNT + 1):
        started = clock()
        try:
            response = client.post(base_url + "/api/trip/plan", json=REQUEST,
                                   headers={TIMING_HEADER: "1"})
        except httpx.RequestError as exc:
            elapsed = (clock() - started) * 1000
            records.append({"request": number, "http_status": None, "http_latency_ms": round(elapsed, 3),
                            "error": type(exc).__name__, "local_snapshot": None,
                            "stage_timings_seconds": None})
            continue
        elapsed = (clock() - started) * 1000
        record = {"request": number, "http_status": response.status_code,
                  "http_latency_ms": round(elapsed, 3), "error": None, "local_snapshot": None,
                  "stage_timings_seconds": None}
        try:
            record["stage_timings_seconds"] = parse_stage_timings(response.headers.get(TIMING_HEADER))
        except (ValueError, OverflowError):
            record["timing_error"] = "Invalid stage timing header"
        if not response.is_success:
            record["error"] = "HTTP error"
        else:
            try:
                result, summary = response_summary(response.json())
                record.update(summary)
                record["local_snapshot"] = check_local_snapshot(result, database)
            except (ValueError, sqlite3.Error, OSError) as exc:
                record["error"] = f"Response or local verification failed: {type(exc).__name__}"
        records.append(record)
    matches = all(r["error"] is None and r["local_snapshot"] is not None
                  and r["local_snapshot"]["matches"] for r in records)
    return {
        "passed": matches,
        "endpoint": base_url + "/api/trip/plan",
        "request_count": REQUEST_COUNT,
        "http_latency_all_attempts": latency_summary([r["http_latency_ms"] for r in records]),
        "internal_stage_latency_ms": stage_summary(records),
        "local_source": (
            "controlled_server_local_only_and_snapshot_matched" if managed and matches else
            "snapshot_matched_server_source_not_proven" if matches else "unconfirmed"
        ),
        "timing_scope": "Client HTTP elapsed time through response body download, including failed attempts. "
                        "JSON parsing and local checks are excluded. Internal server stages are reported "
                        "separately when available; they do not sum to HTTP latency. Response construction "
                        "excludes framework serialization and transport.",
        "requests": records,
    }


def validate_base_url(value: str) -> str:
    parts = urlsplit(value)
    if (parts.scheme not in {"http", "https"} or not parts.hostname or parts.username is not None
            or parts.password is not None or parts.path not in {"", "/"} or parts.query or parts.fragment):
        raise ValueError("Base URL must be an HTTP(S) origin without credentials, path or query")
    _ = parts.port
    return value.rstrip("/")


@contextmanager
def managed_server(database: Path):
    """Start an isolated local-only Uvicorn process and stop only that process."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    env = os.environ.copy()
    env[DATABASE_ENV] = str(database.resolve())
    env[FALLBACK_ENV] = "false"
    base_url = f"http://127.0.0.1:{port}"
    options = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
    process = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1",
         "--port", str(port), "--workers", "1"],
        cwd=Path(__file__).resolve().parents[1], env=env,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **options,
    )
    try:
        deadline = perf_counter() + 30
        with httpx.Client(timeout=1, trust_env=False) as client:
            while perf_counter() < deadline:
                if process.poll() is not None:
                    raise RuntimeError("Managed Uvicorn exited before becoming ready")
                try:
                    if client.get(base_url + "/api/health").status_code == 200 and process.poll() is None:
                        break
                except httpx.RequestError:
                    pass
                sleep(0.2)
            else:
                raise RuntimeError("Managed Uvicorn did not become ready within 30 seconds")
        yield base_url
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True, type=Path, help="Verified local SQLite database")
    parser.add_argument("--base-url", help="Existing server origin (default http://127.0.0.1:8000)")
    parser.add_argument("--server-local-only", action="store_true",
                        help="Confirm the existing server uses this database with Overpass fallback disabled")
    parser.add_argument("--managed", action="store_true",
                        help="Launch an isolated local-only server for this benchmark")
    parser.add_argument("--timeout", type=float, default=180, help="HTTP timeout in seconds (default 180)")
    args = parser.parse_args()
    if args.managed and (args.base_url or args.server_local_only):
        parser.error("--managed cannot be combined with existing-server options")
    if not args.managed and not args.server_local_only:
        parser.error("Confirm the existing server is local-only with --server-local-only, or use --managed")
    try:
        if not math.isfinite(args.timeout) or args.timeout <= 0:
            raise ValueError("Timeout must be positive and finite")
        with closing(open_database(args.database)) as connection:
            if read_extract_bounds(connection) is None:
                raise ValueError("Database lacks extract coverage metadata")
        if args.managed:
            with managed_server(args.database) as base_url:
                with httpx.Client(timeout=args.timeout, trust_env=False) as client:
                    report = run_benchmark(client, base_url, args.database, managed=True)
        else:
            base_url = validate_base_url(args.base_url or "http://127.0.0.1:8000")
            with httpx.Client(timeout=args.timeout, trust_env=False) as client:
                report = run_benchmark(client, base_url, args.database)
    except (OSError, ValueError, sqlite3.Error, RuntimeError) as exc:
        parser.exit(1, f"Benchmark setup failed: {exc}\n")
    print(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False))
    if not report["passed"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
