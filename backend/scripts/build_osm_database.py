"""Build a standalone, read-only-queryable OSM place database from local JSONL.

Run from backend with python -m scripts.build_osm_database --help.
"""

import argparse
from collections.abc import Iterable
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import tempfile

from app.local_places import (
    Bounds, SCHEMA_VERSION, open_database, query_places_in_bbox,
    validate_extract_bounds,
)
from app.places import OSMPlace
from scripts.audit_osm_coverage import read_places
from scripts.ingest_osm_places import extract_bounds_from_boundary, read_geojson

SCHEMA = (
    """CREATE TABLE places (
        id INTEGER PRIMARY KEY,
        stop_id TEXT NOT NULL UNIQUE,
        osm_type TEXT NOT NULL CHECK (osm_type IN ('node', 'way', 'relation')),
        osm_id INTEGER NOT NULL CHECK (osm_id > 0),
        name TEXT,
        category TEXT NOT NULL CHECK (category IN (
            'fuel', 'restaurant', 'cafe', 'viewpoint',
            'historical_attraction', 'natural_attraction', 'tourist_attraction'
        )),
        latitude REAL NOT NULL CHECK (latitude BETWEEN -90 AND 90),
        longitude REAL NOT NULL CHECK (longitude BETWEEN -180 AND 180),
        tags_json TEXT NOT NULL,
        CHECK (stop_id = osm_type || '/' || osm_id)
    )""",
    """CREATE VIRTUAL TABLE places_rtree USING rtree(
        id, min_lon, max_lon, min_lat, max_lat
    )""",
    """CREATE TRIGGER places_insert AFTER INSERT ON places BEGIN
        INSERT INTO places_rtree VALUES (new.id, new.longitude, new.longitude, new.latitude, new.latitude);
        UPDATE build_metadata SET record_count = record_count + 1 WHERE singleton = 1;
    END""",
    """CREATE TRIGGER places_delete AFTER DELETE ON places BEGIN
        DELETE FROM places_rtree WHERE id = old.id;
        UPDATE build_metadata SET record_count = record_count - 1 WHERE singleton = 1;
    END""",
    """CREATE TRIGGER places_update AFTER UPDATE OF id, longitude, latitude ON places BEGIN
        DELETE FROM places_rtree WHERE id = old.id;
        INSERT INTO places_rtree VALUES (new.id, new.longitude, new.longitude, new.latitude, new.latitude);
    END""",
    """CREATE TABLE build_metadata (
        singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
        source_extract TEXT NOT NULL,
        built_at_utc TEXT NOT NULL,
        record_count INTEGER NOT NULL CHECK (record_count >= 0),
        schema_version INTEGER NOT NULL,
        bounds_west REAL,
        bounds_south REAL,
        bounds_east REAL,
        bounds_north REAL,
        CHECK (
            (bounds_west IS NULL AND bounds_south IS NULL AND bounds_east IS NULL AND bounds_north IS NULL)
            OR (bounds_west IS NOT NULL AND bounds_south IS NOT NULL
                AND bounds_east IS NOT NULL AND bounds_north IS NOT NULL
                AND bounds_west >= -180 AND bounds_east <= 180 AND bounds_west < bounds_east
                AND bounds_south >= -90 AND bounds_north <= 90 AND bounds_south < bounds_north)
        )
    )""",
)


def validate_database(connection: sqlite3.Connection) -> None:
    """Check SQLite integrity, metadata, and the RTree's coverage of every row."""
    if connection.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise ValueError("SQLite integrity check failed")
    if connection.execute("SELECT rtreecheck('places_rtree')").fetchone()[0] != "ok":
        raise ValueError("RTree integrity check failed")
    metadata = connection.execute(
        "SELECT record_count, schema_version FROM build_metadata WHERE singleton = 1"
    ).fetchone()
    count = connection.execute("SELECT count(*) FROM places").fetchone()[0]
    index_count = connection.execute("SELECT count(*) FROM places_rtree").fetchone()[0]
    if metadata is None or metadata != (count, SCHEMA_VERSION) or index_count != count:
        raise ValueError("Database metadata or index count mismatch")
    missing = connection.execute("""
        SELECT count(*) FROM places p LEFT JOIN places_rtree r ON r.id = p.id
        WHERE r.id IS NULL OR r.min_lon > p.longitude OR r.max_lon < p.longitude
           OR r.min_lat > p.latitude OR r.max_lat < p.latitude
    """).fetchone()[0]
    if missing:
        raise ValueError("RTree entries do not cover their place coordinates")


def populate_database(connection: sqlite3.Connection, places: Iterable[OSMPlace],
                      source_extract: str, extract_bounds: Bounds | None = None) -> int:
    """Create and populate the schema in one transaction, rolling back on failure."""
    if not isinstance(source_extract, str) or not source_extract.strip():
        raise ValueError("A source extract description is required")
    bounds = validate_extract_bounds(extract_bounds) if extract_bounds is not None else (None,) * 4
    connection.execute("BEGIN IMMEDIATE")
    try:
        for statement in SCHEMA:
            connection.execute(statement)
        count = 0
        for place in places:
            connection.execute("""
                INSERT INTO places (stop_id, osm_type, osm_id, name, category, latitude, longitude, tags_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (place.stop_id, place.osm_type, place.osm_id, place.name, place.category,
                  place.latitude, place.longitude,
                  json.dumps(place.tags, ensure_ascii=False, sort_keys=True, allow_nan=False)))
            count += 1
        connection.execute("INSERT INTO build_metadata VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?)", (
            source_extract, datetime.now(timezone.utc).isoformat(), count, SCHEMA_VERSION, *bounds,
        ))
        validate_database(connection)
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    return count


def build_database(jsonl: Path, output: Path, source_extract: str,
                   extract_boundary: Path | None = None) -> int:
    """Publish a validated database without overwriting an existing file."""
    if output.exists():
        raise FileExistsError(f"Output already exists: {output}")
    bounds = extract_bounds_from_boundary(read_geojson(extract_boundary)) if extract_boundary else None
    # The temporary file is on the destination filesystem for atomic publication.
    fd, temporary = tempfile.mkstemp(prefix=".osm-build-", suffix=".sqlite", dir=output.parent)
    os.close(fd)
    temporary = Path(temporary)
    try:
        connection = sqlite3.connect(temporary, isolation_level=None)
        try:
            count = populate_database(connection, read_places(jsonl), source_extract, bounds)
        finally:
            connection.close()
        if os.name == "nt":
            # Windows rename refuses to replace an existing destination.
            os.rename(temporary, output)
        else:
            # POSIX rename can overwrite. A hard link publishes without clobbering.
            os.link(temporary, output)
        return count
    finally:
        temporary.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--places", type=Path, required=True, help="Normalized ingestion JSONL")
    parser.add_argument("--output", type=Path, required=True, help="New SQLite file; must not exist")
    parser.add_argument("--source-extract", required=True, help="Source extract name and snapshot date")
    parser.add_argument("--extract-boundary", type=Path,
                        help="Same WGS84 GeoJSON boundary supplied during ingestion")
    args = parser.parse_args()
    try:
        count = build_database(args.places, args.output, args.source_extract, args.extract_boundary)
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.exit(1, f"Database build failed: {exc}\n")
    print(json.dumps({"output": str(args.output), "record_count": count, "schema_version": SCHEMA_VERSION}, indent=2))


if __name__ == "__main__":
    main()
