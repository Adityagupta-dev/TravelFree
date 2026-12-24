"""Verify and benchmark a local OSM database read-only. Outputs JSON to stdout."""

import argparse
from contextlib import closing
from datetime import datetime, timedelta
import json
from pathlib import Path
import re
import sqlite3
from statistics import median
from time import perf_counter

from app.places import OSMPlace
from app.local_places import READABLE_SCHEMA_VERSIONS, decode_place_row, read_extract_bounds
from scripts.build_osm_database import (
    SCHEMA_VERSION,
    open_database,
    query_places_in_bbox,
)


def verify_database(connection: sqlite3.Connection) -> dict:
    """Inspect metadata and index consistency without changing the database."""
    row = connection.execute("""
        SELECT source_extract, built_at_utc, record_count, schema_version
        FROM build_metadata WHERE singleton = 1
    """).fetchone()
    if row is None:
        raise ValueError("Database metadata is missing")
    source, timestamp, recorded_count, version = row
    try:
        built_at = datetime.fromisoformat(timestamp)
        valid_timestamp = built_at.utcoffset() == timedelta(0)
    except (TypeError, ValueError):
        valid_timestamp = False
    count = connection.execute("SELECT count(*) FROM places").fetchone()[0]
    rtree_count = connection.execute("SELECT count(*) FROM places_rtree").fetchone()[0]
    missing = connection.execute("""
        SELECT count(*) FROM places p LEFT JOIN places_rtree r ON r.id = p.id
        WHERE r.id IS NULL
    """).fetchone()[0]
    orphaned = connection.execute("""
        SELECT count(*) FROM places_rtree r LEFT JOIN places p ON p.id = r.id
        WHERE p.id IS NULL
    """).fetchone()[0]
    uncovered = connection.execute("""
        SELECT count(*) FROM places p JOIN places_rtree r ON r.id = p.id
        WHERE r.min_lon > p.longitude OR r.max_lon < p.longitude
           OR r.min_lat > p.latitude OR r.max_lat < p.latitude
    """).fetchone()[0]
    integrity = [row[0] for row in connection.execute("PRAGMA integrity_check")]
    rtree_integrity = connection.execute("SELECT rtreecheck('places_rtree')").fetchone()[0]
    categories = dict(connection.execute("SELECT category, count(*) FROM places GROUP BY category"))
    types = dict(connection.execute("SELECT osm_type, count(*) FROM places GROUP BY osm_type"))
    passed = (
        version in READABLE_SCHEMA_VERSIONS and isinstance(source, str) and bool(source.strip())
        and valid_timestamp and recorded_count == count and count == rtree_count
        and missing == orphaned == uncovered == 0 and integrity == ["ok"] and rtree_integrity == "ok"
    )
    return {
        "passed": passed,
        "metadata": {"source_extract": source, "built_at_utc": timestamp,
                     "record_count": recorded_count, "schema_version": version,
                     "extract_bounds_west_south_east_north": read_extract_bounds(connection)},
        "expected_schema_version": SCHEMA_VERSION,
        "places_count": count,
        "by_category": categories,
        "by_osm_type": types,
        "rtree_count": rtree_count,
        "missing_rtree_entries": missing,
        "orphaned_rtree_entries": orphaned,
        "rtree_entries_not_covering_coordinates": uncovered,
        "sqlite_integrity": integrity,
        "rtree_integrity": rtree_integrity,
    }


def full_scan(connection: sqlite3.Connection, bbox: tuple[float, float, float, float]) -> list[OSMPlace]:
    """Equivalent inclusive bounds and object decoding, with no spatial index."""
    west, south, east, north = bbox
    rows = connection.execute("""
        SELECT stop_id, osm_type, osm_id, name, category, latitude, longitude, tags_json
        FROM places NOT INDEXED
        WHERE longitude BETWEEN ? AND ? AND latitude BETWEEN ? AND ?
        ORDER BY id
    """, (west, east, south, north))
    return [decode_place_row(row) for row in rows]


def representative_boxes(connection: sqlite3.Connection) -> dict[str, tuple[float, float, float, float]]:
    """Choose deterministic small boxes across the data and guaranteed empty/broad cases."""
    count = connection.execute("SELECT count(*) FROM places").fetchone()[0]
    boxes = {}
    for label, fraction, fallback in (
        ("west_sample", 0.1, (72.88, 19.07)),
        ("middle_sample", 0.5, (73.5, 17.0)),
        ("east_sample", 0.9, (73.83, 15.49)),
    ):
        if count:
            lon, lat = connection.execute(
                "SELECT longitude, latitude FROM places ORDER BY longitude, latitude, id LIMIT 1 OFFSET ?",
                (int((count - 1) * fraction),),
            ).fetchone()
        else:
            lon, lat = fallback
        boxes[label] = (max(-180, lon - 0.05), max(-90, lat - 0.05),
                        min(180, lon + 0.05), min(90, lat + 0.05))
    # Choose a longitude interval strictly inside the largest unoccupied gap.
    longitudes = [-180.0, *(row[0] for row in connection.execute(
        "SELECT DISTINCT longitude FROM places ORDER BY longitude"
    )), 180.0]
    left, right = max(zip(longitudes, longitudes[1:]), key=lambda pair: pair[1] - pair[0])
    middle = (left + right) / 2
    half_width = min(0.001, (right - left) / 4)
    boxes["empty"] = (middle - half_width, -0.001, middle + half_width, 0.001)
    boxes["broad"] = (-180, -90, 180, 90)
    return boxes


def query_plan(connection: sqlite3.Connection, bbox) -> list[str]:
    """Explain the actual builder query, including its bound values."""
    statements = []
    connection.set_trace_callback(statements.append)
    try:
        query_places_in_bbox(connection, bbox)
    finally:
        connection.set_trace_callback(None)
    if len(statements) != 1:
        raise ValueError("Could not capture the RTree query")
    return [row[3] for row in connection.execute("EXPLAIN QUERY PLAN " + statements[0])]


def benchmark_box(connection: sqlite3.Connection, bbox, runs: int) -> dict:
    """Warm both queries, then alternate their order to reduce ordering bias."""
    if isinstance(runs, bool) or not isinstance(runs, int) or runs < 1:
        raise ValueError("Runs must be a positive integer")
    indexed = query_places_in_bbox(connection, bbox)
    scanned = full_scan(connection, bbox)
    matches = indexed == scanned
    plan = query_plan(connection, bbox)
    timings = {"rtree": [], "full_scan": []}
    methods = (("rtree", query_places_in_bbox), ("full_scan", full_scan))
    for index in range(runs):
        for label, method in methods if index % 2 == 0 else reversed(methods):
            started = perf_counter()
            result = method(connection, bbox)
            timings[label].append((perf_counter() - started) * 1000)
            matches = matches and result == scanned
    # A row-ID lookup alone is not evidence of spatial constraint use.
    spatial_index = any(
        "VIRTUAL TABLE INDEX" in detail.upper() and re.search(r"[BD][0-3]", detail)
        for detail in plan
    )
    return {
        "bbox_west_south_east_north": bbox,
        "rtree_count": len(indexed),
        "full_scan_count": len(scanned),
        "results_match": matches,
        "spatial_index_in_query_plan": bool(spatial_index),
        "explain_query_plan": plan,
        "median_ms": {label: round(median(values), 6) for label, values in timings.items()},
    }


def verify_and_benchmark(path: Path, runs: int = 9) -> dict:
    if isinstance(runs, bool) or not isinstance(runs, int) or runs < 1:
        raise ValueError("Runs must be a positive integer")
    with closing(open_database(path)) as connection:
        verification = verify_database(connection)
        boxes = representative_boxes(connection)
        benchmarks = {label: benchmark_box(connection, bbox, runs) for label, bbox in boxes.items()}
    passed = verification["passed"] and all(
        result["results_match"] and result["spatial_index_in_query_plan"] for result in benchmarks.values()
    ) and benchmarks["empty"]["rtree_count"] == 0
    return {
        "passed": passed,
        "verification": verification,
        "runs_per_query": runs,
        "timing_scope": "Warm local SQLite queries including OSMPlace decoding; excludes setup and verification.",
        "benchmark_limitations": (
            "Timings depend on hardware, cache state and query selectivity. "
            "They do not measure end-to-end trip-planning performance."
        ),
        "benchmarks": benchmarks,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True, type=Path, help="Existing SQLite database")
    parser.add_argument("--runs", type=int, default=9, help="Timed repetitions per method and box (default 9)")
    args = parser.parse_args()
    try:
        report = verify_and_benchmark(args.database, args.runs)
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.exit(1, f"Database verification failed: {exc}\n")
    print(json.dumps(report, indent=2, allow_nan=False))
    if not report["passed"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
