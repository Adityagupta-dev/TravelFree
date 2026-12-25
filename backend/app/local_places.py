"""Read-only access to the local OSM SQLite schema."""

import json
import math
from pathlib import Path
import sqlite3

from app.places import OSMPlace, parse_osm_element
from app.performance import measure_stage

SCHEMA_VERSION = 3
READABLE_SCHEMA_VERSIONS = (1, 2, SCHEMA_VERSION)

Bounds = tuple[float, float, float, float]  # west, south, east, north


def validate_extract_bounds(bounds) -> Bounds:
    """Validate a non-wrapping WGS84 extract rectangle."""
    if not isinstance(bounds, (list, tuple)) or len(bounds) != 4:
        raise ValueError("Extract bounds must contain west, south, east, north")
    if any(isinstance(v, bool) or not isinstance(v, (int, float))
           or (isinstance(v, float) and not math.isfinite(v)) for v in bounds):
        raise ValueError("Extract bounds must be finite numbers")
    west, south, east, north = bounds
    if not (-180 <= west < east <= 180 and -90 <= south < north <= 90):
        raise ValueError("Extract bounds must be ordered, non-empty WGS84 bounds")
    return float(west), float(south), float(east), float(north)


def read_extract_bounds(connection: sqlite3.Connection) -> Bounds | None:
    """Return declared bounds, or None for legacy or missing/invalid coverage."""
    version = connection.execute(
        "SELECT schema_version FROM build_metadata WHERE singleton = 1"
    ).fetchone()
    if version == (1,):
        return None
    if version is None or version[0] not in READABLE_SCHEMA_VERSIONS:
        raise ValueError("Unsupported or missing database schema version")
    row = connection.execute("""
        SELECT bounds_west, bounds_south, bounds_east, bounds_north
        FROM build_metadata WHERE singleton = 1
    """).fetchone()
    try:
        return validate_extract_bounds(row)
    except ValueError:
        return None


def open_database(path: Path) -> sqlite3.Connection:
    """Open an existing database read-only. The caller must close it."""
    connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        version = connection.execute(
            "SELECT schema_version FROM build_metadata WHERE singleton = 1"
        ).fetchone()
        if version is None or version[0] not in READABLE_SCHEMA_VERSIONS:
            raise ValueError("Unsupported or missing database schema version")
    except BaseException:
        connection.close()
        raise
    return connection


def decode_place_row(row) -> OSMPlace:
    """Validate stored records before returning them to the application."""
    stop_id, osm_type, osm_id, name, category, latitude, longitude, tags_json = row
    tags = json.loads(tags_json)
    place = parse_osm_element({
        "type": osm_type, "id": osm_id, "tags": tags,
        "lat": latitude, "lon": longitude,
        "center": {"lat": latitude, "lon": longitude},
    })
    if place is None or (place.stop_id, place.name, place.category) != (stop_id, name, category):
        raise ValueError("Local database contains an invalid place record")
    return place


def query_places_in_bbox(connection: sqlite3.Connection,
                         bbox: tuple[float, float, float, float]) -> list[OSMPlace]:
    """Return places in inclusive (west, south, east, north) WGS84 bounds."""
    if not isinstance(bbox, (tuple, list)) or len(bbox) != 4:
        raise ValueError("bbox must contain west, south, east, north")
    if any(isinstance(v, bool) or not isinstance(v, (int, float))
           or (isinstance(v, float) and not math.isfinite(v)) for v in bbox):
        raise ValueError("bbox coordinates must be finite numbers")
    west, south, east, north = bbox
    if not (-180 <= west <= east <= 180 and -90 <= south <= north <= 90):
        raise ValueError("bbox bounds are out of range or reversed")
    # RTree bounds are outward-rounded float32. Recheck the original values.
    with measure_stage("sqlite_bbox_query"):
        rows = connection.execute("""
        SELECT p.stop_id, p.osm_type, p.osm_id, p.name, p.category,
               p.latitude, p.longitude, p.tags_json
        FROM places_rtree r JOIN places p ON p.id = r.id
        WHERE r.min_lon <= ? AND r.max_lon >= ? AND r.min_lat <= ? AND r.max_lat >= ?
          AND p.longitude BETWEEN ? AND ? AND p.latitude BETWEEN ? AND ?
        ORDER BY p.id
        """, (east, west, north, south, west, east, south, north))
        return [decode_place_row(row) for row in rows]
