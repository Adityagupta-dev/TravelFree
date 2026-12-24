from contextlib import closing
from datetime import datetime, timezone
import json
import sqlite3

import pytest
from shapely.geometry import box, mapping

from app import place_discovery as discovery
from app import trip_planning
from app.local_places import open_database, query_places_in_bbox, read_extract_bounds
from app.places import OSMPlace
from app.schemas import TripPlanRequest
from scripts import build_osm_database as builder
from scripts import verify_osm_database as verifier

ROUTE = {"type": "LineString", "coordinates": [[72.88, 19.07], [73.08, 19.27]]}
INSIDE = (72.8, 19.0, 73.2, 19.4)
STATION = OSMPlace("node/1", "node", 1, None, "fuel", 19.17, 72.98, {"amenity": "fuel"})


def make_db(tmp_path, bounds=INSIDE, places=(STATION,)):
    path = tmp_path / "places.sqlite"
    with closing(sqlite3.connect(path, isolation_level=None)) as connection:
        builder.populate_database(connection, places, "test extract", bounds)
    return path


@pytest.fixture(autouse=True)
def no_external_services(monkeypatch):
    monkeypatch.delenv(discovery.DATABASE_ENV, raising=False)
    monkeypatch.delenv(discovery.FALLBACK_ENV, raising=False)

    async def forbidden(*args):
        pytest.fail("Unexpected Overpass request")

    monkeypatch.setattr(discovery.overpass, "discover_places", forbidden)


def test_builder_persists_supplied_boundary_envelope(tmp_path):
    source = tmp_path / "places.jsonl"
    source.write_text("", encoding="utf-8")
    boundary = tmp_path / "boundary.geojson"
    boundary.write_text(json.dumps({"type": "Feature", "geometry": mapping(box(*INSIDE))}), encoding="utf-8")
    output = tmp_path / "places.sqlite"
    builder.build_database(source, output, "test extract", boundary)
    with closing(open_database(output)) as connection:
        assert read_extract_bounds(connection) == INSIDE
        assert verifier.verify_database(connection)["metadata"]["extract_bounds_west_south_east_north"] == INSIDE


@pytest.mark.asyncio
@pytest.mark.parametrize(("bounds", "expected", "reason"), [
    (INSIDE, "covered_with_results", None),
    ((72.8, 19.0, 73.0, 19.4), "coverage_unavailable", "outside_bounds"),
    ((72.875, 19.065, 73.085, 19.275), "coverage_unavailable", "outside_bounds"),
    ((75, 20, 76, 21), "coverage_unavailable", "outside_bounds"),
    (None, "coverage_unavailable", "missing_metadata"),
])
async def test_route_corridor_coverage_states(tmp_path, monkeypatch, bounds, expected, reason):
    path = make_db(tmp_path, bounds)
    if expected == "coverage_unavailable":
        def unexpected_query(*args):
            pytest.fail("Places must not be queried without coverage")
        monkeypatch.setattr(discovery, "query_places_in_bbox", unexpected_query)
    result = discovery.discover_local_places(ROUTE, path)
    assert result.status == expected
    assert result.reason == reason
    assert result.places == ([STATION] if expected == "covered_with_results" else [])


@pytest.mark.asyncio
async def test_covered_empty_does_not_fall_back(tmp_path, monkeypatch):
    path = make_db(tmp_path, places=())
    monkeypatch.setenv(discovery.DATABASE_ENV, str(path))
    monkeypatch.setenv(discovery.FALLBACK_ENV, "true")
    assert discovery.discover_local_places(ROUTE, path).status == "covered_empty"
    assert await discovery.discover_places(ROUTE) == []


@pytest.mark.asyncio
async def test_missing_metadata_can_use_fallback(tmp_path, monkeypatch):
    path = make_db(tmp_path, None)
    monkeypatch.setenv(discovery.DATABASE_ENV, str(path))
    monkeypatch.setenv(discovery.FALLBACK_ENV, "true")

    async def fallback(geometry):
        assert geometry == ROUTE
        return [STATION]

    monkeypatch.setattr(discovery.overpass, "discover_places", fallback)
    assert await discovery.discover_places(ROUTE) == [STATION]


@pytest.mark.asyncio
@pytest.mark.parametrize("fallback_enabled", [False, True])
async def test_uncovered_route_fallback_or_clear_warning(tmp_path, monkeypatch, fallback_enabled):
    path = make_db(tmp_path, (72.8, 19.0, 73.0, 19.4))
    monkeypatch.setenv(discovery.DATABASE_ENV, str(path))
    monkeypatch.setenv(discovery.FALLBACK_ENV, str(fallback_enabled))
    calls = []

    async def fallback(geometry):
        calls.append(geometry)
        return [STATION]

    monkeypatch.setattr(discovery.overpass, "discover_places", fallback)
    if fallback_enabled:
        assert await discovery.discover_places(ROUTE) == [STATION]
        assert calls == [ROUTE]
    else:
        with pytest.raises(discovery.LocalPlacesCoverageError, match="outside"):
            await discovery.discover_places(ROUTE)
        assert calls == []


@pytest.mark.asyncio
async def test_missing_coverage_warning_reaches_trip_result(tmp_path, monkeypatch):
    path = make_db(tmp_path, None)
    monkeypatch.setenv(discovery.DATABASE_ENV, str(path))

    async def route(*args):
        return {"geometry": ROUTE, "distance_km": 50, "duration_seconds": 3600,
                "duration_minutes": 60, "waypoints": None}

    monkeypatch.setattr(trip_planning, "get_route", route)
    request = TripPlanRequest(origin="Mumbai", destination="Panaji", vehicle={
        "mileage_kmpl": 20, "tank_capacity_l": 50, "current_fuel_l": 10,
    })
    result = await trip_planning.plan_trip(request)
    assert result.places_discovery_status == "unavailable"
    assert any("coverage metadata is missing" in warning for warning in result.warnings)
    assert any("Place discovery is unavailable" in warning for warning in result.warnings)


def test_v1_database_remains_readable_but_coverage_is_unknown(tmp_path):
    path = tmp_path / "legacy.sqlite"
    with closing(sqlite3.connect(path, isolation_level=None)) as connection:
        for statement in builder.SCHEMA[:-1]:
            connection.execute(statement)
        connection.execute("""CREATE TABLE build_metadata (
            singleton INTEGER PRIMARY KEY, source_extract TEXT, built_at_utc TEXT,
            record_count INTEGER, schema_version INTEGER)""")
        connection.execute("INSERT INTO build_metadata VALUES (1, ?, ?, 0, 1)",
                           ("legacy", datetime.now(timezone.utc).isoformat()))
        connection.execute("""INSERT INTO places
            (stop_id, osm_type, osm_id, name, category, latitude, longitude, tags_json)
            VALUES ('node/1', 'node', 1, NULL, 'fuel', 19.17, 72.98, '{"amenity":"fuel"}')""")
    with closing(open_database(path)) as connection:
        assert read_extract_bounds(connection) is None
        assert query_places_in_bbox(connection, INSIDE) == [STATION]
        assert verifier.verify_database(connection)["passed"]
    result = discovery.discover_local_places(ROUTE, path)
    assert (result.status, result.reason) == ("coverage_unavailable", "missing_metadata")


def test_missing_database_has_separate_state(tmp_path):
    result = discovery.discover_local_places(ROUTE, tmp_path / "missing.sqlite")
    assert (result.status, result.reason) == ("database_unavailable", "database_error")


@pytest.mark.parametrize("bounds", [
    (0, 0, 0, 1), (180, 0, -180, 1), (0, -91, 1, 1),
    (0, 0, float("nan"), 1), (False, 0, 1, 1), (0, None, 1, 1),
])
def test_invalid_bounds_rejected(tmp_path, bounds):
    with closing(sqlite3.connect(tmp_path / "test.sqlite", isolation_level=None)) as connection:
        with pytest.raises(ValueError, match="bounds"):
            builder.populate_database(connection, [], "test", bounds)
