from dataclasses import asdict
import json
import sqlite3

import pytest

from app.places import OSMPlace
from scripts import build_osm_database as builder
from scripts import verify_osm_database as verify


def make_database(tmp_path, places):
    source, output = tmp_path / "places.jsonl", tmp_path / "places.sqlite"
    source.write_text("".join(json.dumps(asdict(p)) + "\n" for p in places), encoding="utf-8")
    builder.build_database(source, output, "synthetic test extract")
    return output


def place(number, lon, lat, category="fuel", kind="node"):
    tags = {
        "fuel": {"amenity": "fuel"},
        "restaurant": {"amenity": "restaurant"},
        "cafe": {"amenity": "cafe"},
        "viewpoint": {"tourism": "viewpoint"},
        "historical_attraction": {"tourism": "attraction", "historic": "castle"},
        "natural_attraction": {"tourism": "attraction", "natural": "peak"},
        "tourist_attraction": {"tourism": "attraction"},
    }[category]
    return OSMPlace(f"{kind}/{number}", kind, number, None, category, lat, lon, tags)


def test_verification_and_benchmarks_are_read_only(tmp_path):
    path = make_database(tmp_path, [
        place(1, 72.88, 19.07), place(2, 73.0, 18.5, "restaurant", "way"),
        place(3, 73.83, 15.49, "viewpoint", "relation"), place(4, 73.1, 17, "cafe"),
        place(5, 73.2, 17.1, "historical_attraction"),
        place(6, 73.3, 17.2, "natural_attraction"),
        place(7, 73.4, 17.3, "tourist_attraction"),
    ])
    original = path.read_bytes()
    report = verify.verify_and_benchmark(path, runs=2)
    assert report["passed"]
    check = report["verification"]
    assert check["places_count"] == check["rtree_count"] == 7
    assert check["by_category"] == {
        "fuel": 1, "restaurant": 1, "cafe": 1, "viewpoint": 1,
        "historical_attraction": 1, "natural_attraction": 1, "tourist_attraction": 1,
    }
    assert check["by_osm_type"] == {"node": 5, "way": 1, "relation": 1}
    assert check["missing_rtree_entries"] == check["orphaned_rtree_entries"] == 0
    assert report["benchmarks"]["empty"]["rtree_count"] == 0
    assert report["benchmarks"]["broad"]["rtree_count"] == 7
    for result in report["benchmarks"].values():
        assert result["results_match"] and result["spatial_index_in_query_plan"]
        assert any("VIRTUAL TABLE INDEX" in line for line in result["explain_query_plan"])
        assert result["median_ms"]["rtree"] >= 0
        assert result["median_ms"]["full_scan"] >= 0
    assert path.read_bytes() == original


def test_empty_database_is_benchmarkable(tmp_path):
    path = make_database(tmp_path, [])
    report = verify.verify_and_benchmark(path, runs=1)
    assert report["passed"]
    assert report["verification"]["places_count"] == 0
    assert all(b["rtree_count"] == 0 for b in report["benchmarks"].values())


def test_full_scan_matches_inclusive_rtree_bounds(tmp_path):
    path = make_database(tmp_path, [place(1, 72.88, 19.07), place(2, 72.88000001, 19.07)])
    connection = builder.open_database(path)
    try:
        bounds = (72.88, 19.07, 72.88, 19.07)
        assert verify.full_scan(connection, bounds) == builder.query_places_in_bbox(connection, bounds)
        assert len(verify.full_scan(connection, bounds)) == 1
    finally:
        connection.close()


def test_missing_and_orphaned_entries_are_reported(tmp_path):
    path = make_database(tmp_path, [place(1, 72.88, 19.07)])
    connection = sqlite3.connect(path)
    try:
        connection.execute("DELETE FROM places_rtree WHERE id = 1")
        connection.execute("INSERT INTO places_rtree VALUES (999, 72, 72, 19, 19)")
        connection.commit()
    finally:
        connection.close()
    report = verify.verify_and_benchmark(path, runs=1)
    assert not report["passed"]
    assert report["verification"]["missing_rtree_entries"] == 1
    assert report["verification"]["orphaned_rtree_entries"] == 1
    assert not report["benchmarks"]["broad"]["results_match"]


def test_index_bounds_and_metadata_mismatches_are_detected(tmp_path):
    path = make_database(tmp_path, [place(1, 72.88, 19.07)])
    connection = sqlite3.connect(path)
    try:
        connection.execute("UPDATE places_rtree SET min_lon = 70, max_lon = 71 WHERE id = 1")
        connection.execute("UPDATE build_metadata SET record_count = 5")
        connection.commit()
    finally:
        connection.close()
    report = verify.verify_and_benchmark(path, runs=1)
    assert not report["passed"]
    assert report["verification"]["rtree_entries_not_covering_coordinates"] == 1
    assert report["verification"]["metadata"]["record_count"] == 5


@pytest.mark.parametrize("runs", [0, -1, True, 1.5])
def test_invalid_run_counts_rejected(tmp_path, runs):
    with pytest.raises(ValueError, match="positive integer"):
        verify.verify_and_benchmark(tmp_path / "missing.sqlite", runs)


def test_unsupported_schema_and_missing_database_are_not_modified(tmp_path):
    missing = tmp_path / "missing.sqlite"
    with pytest.raises(sqlite3.OperationalError):
        verify.verify_and_benchmark(missing)
    assert not missing.exists()
    path = make_database(tmp_path, [])
    connection = sqlite3.connect(path)
    try:
        connection.execute("UPDATE build_metadata SET schema_version = 999")
        connection.commit()
    finally:
        connection.close()
    with pytest.raises(ValueError, match="schema version"):
        verify.verify_and_benchmark(path)
