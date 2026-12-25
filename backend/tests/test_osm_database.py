import json
from dataclasses import asdict, replace
import sqlite3

import pytest

from app.local_places import read_extract_bounds
from app.places import OSMPlace
from scripts import build_osm_database as db


def place(number, lon=72.88, lat=19.07, name=None, kind="node", category="fuel"):
    tags = {
        "fuel": {"amenity": "fuel"},
        "restaurant": {"amenity": "restaurant"},
        "cafe": {"amenity": "cafe"},
        "viewpoint": {"tourism": "viewpoint"},
        "historical_attraction": {"tourism": "attraction", "historic": "castle"},
        "natural_attraction": {"tourism": "attraction", "natural": "peak"},
        "tourist_attraction": {"tourism": "attraction"},
    }[category]
    if name is not None:
        tags["name"] = name
    return OSMPlace(f"{kind}/{number}", kind, number, name, category, lat, lon, tags)


def write_jsonl(path, places):
    path.write_text("".join(json.dumps(asdict(p)) + "\n" for p in places), encoding="utf-8")


def test_import_round_trip_metadata_and_read_only_reopen(tmp_path):
    places = [place(1, name="Pump"), place(2, kind="way", category="restaurant"),
              place(3, kind="relation", category="viewpoint")]
    source, output = tmp_path / "places.jsonl", tmp_path / "places.sqlite"
    write_jsonl(source, places)
    assert db.build_database(source, output, "Western Zone snapshot") == 3
    connection = db.open_database(output)
    try:
        assert db.query_places_in_bbox(connection, (72, 19, 73, 20)) == places
        metadata = connection.execute(
            "SELECT source_extract, built_at_utc, record_count, schema_version FROM build_metadata"
        ).fetchone()
        assert metadata[0] == "Western Zone snapshot"
        assert metadata[1].endswith("+00:00")
        assert metadata[2:] == (3, db.SCHEMA_VERSION)
        assert places[1].name is None
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            connection.execute("DELETE FROM places")
    finally:
        connection.close()
    connection = db.open_database(output)
    connection.close()


def test_rtree_lookup_rechecks_original_precision_and_includes_boundaries(tmp_path):
    source, output = tmp_path / "places.jsonl", tmp_path / "places.sqlite"
    places = [place(1, 72.88, 19.07), place(2, 72.88000001, 19.07),
              place(3, 72.87999999, 19.07), place(4, 72.88, 19.07000001)]
    write_jsonl(source, places)
    db.build_database(source, output, "test")
    connection = db.open_database(output)
    try:
        assert connection.execute("SELECT count(*) FROM places_rtree").fetchone() == (4,)
        assert db.query_places_in_bbox(connection, (72.88, 19.07, 72.88, 19.07)) == [places[0]]
        assert db.query_places_in_bbox(connection, (72.87999999, 19.07, 72.88000001, 19.07)) == places[:3]
        assert db.query_places_in_bbox(connection, (73, 20, 74, 21)) == []
    finally:
        connection.close()


def test_index_and_count_follow_writes():
    connection = sqlite3.connect(":memory:", isolation_level=None)
    try:
        db.populate_database(connection, [place(1)], "test")
        connection.execute("UPDATE places SET longitude = 73 WHERE stop_id = 'node/1'")
        assert db.query_places_in_bbox(connection, (72, 19, 72.9, 20)) == []
        assert db.query_places_in_bbox(connection, (73, 19, 73, 20))[0].stop_id == "node/1"
        connection.execute("""INSERT INTO places
            (stop_id, osm_type, osm_id, name, category, latitude, longitude, tags_json)
            VALUES ('node/2', 'node', 2, NULL, 'fuel', 19, 73, '{"amenity":"fuel"}')""")
        assert connection.execute("SELECT count(*) FROM places_rtree").fetchone() == (2,)
        connection.execute("DELETE FROM places WHERE stop_id = 'node/1'")
        db.validate_database(connection)
        assert connection.execute("SELECT record_count FROM build_metadata").fetchone() == (1,)
    finally:
        connection.close()


def test_empty_database_is_valid(tmp_path):
    source, output = tmp_path / "empty.jsonl", tmp_path / "empty.sqlite"
    source.write_text("", encoding="utf-8")
    assert db.build_database(source, output, "empty test") == 0
    connection = db.open_database(output)
    try:
        assert db.query_places_in_bbox(connection, (72, 19, 73, 20)) == []
        db.validate_database(connection)
    finally:
        connection.close()


@pytest.mark.parametrize("category", [
    "historical_attraction", "natural_attraction", "tourist_attraction",
])
def test_schema_v3_round_trips_new_categories_and_tags(tmp_path, category):
    item = place(1, category=category, name="Mapped feature")
    source, output = tmp_path / "places.jsonl", tmp_path / "places.sqlite"
    write_jsonl(source, [item])

    assert db.build_database(source, output, "test") == 1
    with db.open_database(output) as connection:
        assert connection.execute(
            "SELECT schema_version FROM build_metadata"
        ).fetchone() == (3,)
        assert db.query_places_in_bbox(connection, (72, 19, 73, 20)) == [item]
        assert db.validate_database(connection) is None


def test_schema_v3_rejects_unknown_categories():
    connection = sqlite3.connect(":memory:", isolation_level=None)
    try:
        db.populate_database(connection, [], "test")
        with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint failed"):
            connection.execute("""INSERT INTO places
                (stop_id, osm_type, osm_id, name, category, latitude, longitude, tags_json)
                VALUES ('node/9', 'node', 9, NULL, 'unclassified', 19, 73, '{}')""")
    finally:
        connection.close()


def test_version_two_database_remains_readable_and_unchanged(tmp_path):
    path = tmp_path / "version-two.sqlite"
    with sqlite3.connect(path) as connection:
        connection.executescript("""
            CREATE TABLE places (
                id INTEGER PRIMARY KEY,
                stop_id TEXT NOT NULL UNIQUE,
                osm_type TEXT NOT NULL CHECK (osm_type IN ('node', 'way', 'relation')),
                osm_id INTEGER NOT NULL CHECK (osm_id > 0),
                name TEXT,
                category TEXT NOT NULL CHECK (category IN ('fuel', 'restaurant', 'cafe', 'viewpoint')),
                latitude REAL NOT NULL CHECK (latitude BETWEEN -90 AND 90),
                longitude REAL NOT NULL CHECK (longitude BETWEEN -180 AND 180),
                tags_json TEXT NOT NULL,
                CHECK (stop_id = osm_type || '/' || osm_id)
            );
            CREATE VIRTUAL TABLE places_rtree USING rtree(id, min_lon, max_lon, min_lat, max_lat);
            CREATE TABLE build_metadata (
                singleton INTEGER PRIMARY KEY, source_extract TEXT NOT NULL,
                built_at_utc TEXT NOT NULL, record_count INTEGER NOT NULL,
                schema_version INTEGER NOT NULL, bounds_west REAL, bounds_south REAL,
                bounds_east REAL, bounds_north REAL
            );
            INSERT INTO places VALUES
                (1, 'node/1', 'node', 1, 'Old pump', 'fuel', 19.07, 72.88,
                 '{"amenity":"fuel","name":"Old pump"}');
            INSERT INTO places_rtree VALUES (1, 72.88, 72.88, 19.07, 19.07);
        """)
        connection.execute(
            "INSERT INTO build_metadata VALUES (1, ?, ?, 1, 2, 72.0, 18.0, 74.0, 20.0)",
            ("existing v2 extract", "2026-12-22T00:00:00+00:00"),
        )
    original = path.read_bytes()

    with db.open_database(path) as connection:
        assert read_extract_bounds(connection) == (72.0, 18.0, 74.0, 20.0)
        assert db.query_places_in_bbox(connection, (72, 19, 73, 20)) == [place(1, name="Old pump")]

    assert path.read_bytes() == original


def test_duplicate_ids_roll_back_schema_and_rows():
    connection = sqlite3.connect(":memory:", isolation_level=None)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            db.populate_database(connection, [place(1), place(1)], "test")
        assert connection.execute("SELECT name FROM sqlite_master WHERE name = 'places'").fetchone() is None
        db.populate_database(connection, [place(1)], "test")
        db.validate_database(connection)
    finally:
        connection.close()


def test_failed_build_leaves_no_published_or_temporary_database(tmp_path, monkeypatch):
    source, output = tmp_path / "places.jsonl", tmp_path / "places.sqlite"
    source.write_text("invalid JSON\n", encoding="utf-8")
    with pytest.raises(ValueError, match="line 1"):
        db.build_database(source, output, "test")
    assert not output.exists()
    assert list(tmp_path.glob(".osm-build-*")) == []

    def failing_places(_):
        yield place(1)
        raise ValueError("interrupted import")

    monkeypatch.setattr(db, "read_places", failing_places)
    with pytest.raises(ValueError, match="interrupted"):
        db.build_database(source, output, "test")
    assert not output.exists()
    assert list(tmp_path.glob(".osm-build-*")) == []


def test_existing_database_is_never_overwritten(tmp_path):
    source, output = tmp_path / "places.jsonl", tmp_path / "places.sqlite"
    write_jsonl(source, [place(1)])
    db.build_database(source, output, "test")
    original = output.read_bytes()
    with pytest.raises(FileExistsError):
        db.build_database(source, output, "replacement")
    assert output.read_bytes() == original


def test_validation_detects_missing_index_entries():
    connection = sqlite3.connect(":memory:", isolation_level=None)
    try:
        db.populate_database(connection, [place(1)], "test")
        connection.execute("DELETE FROM places_rtree")
        with pytest.raises(ValueError, match="index count"):
            db.validate_database(connection)
    finally:
        connection.close()


@pytest.mark.parametrize("bbox", [
    (73, 19, 72, 20), (72, 20, 73, 19), (-181, 0, 0, 1),
    (0, -91, 1, 0), (0, 0, float("nan"), 1), (True, 0, 1, 1), (0, 1),
])
def test_invalid_bounding_boxes(bbox):
    with pytest.raises(ValueError):
        db.query_places_in_bbox(None, bbox)


def test_open_missing_database_does_not_create_it(tmp_path):
    path = tmp_path / "missing.sqlite"
    with pytest.raises(sqlite3.OperationalError):
        db.open_database(path)
    assert not path.exists()
