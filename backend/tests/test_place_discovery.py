from contextlib import closing
import sqlite3

import pytest

from app import place_discovery as discovery
from app import trip_planning
from app.places import OSMPlace, OverpassMalformedResponseError, OverpassUnavailableError
from app.schemas import TripPlanRequest
from scripts.build_osm_database import populate_database

ROUTE = {"type": "LineString", "coordinates": [[72.88, 19.07], [73.08, 19.27]]}


def place(number, lon, lat, category="fuel", name=None):
    tags = {
        "fuel": {"amenity": "fuel"},
        "restaurant": {"amenity": "restaurant"},
        "cafe": {"amenity": "cafe"},
        "viewpoint": {"tourism": "viewpoint"},
        "historical_attraction": {"tourism": "attraction", "historic": "castle"},
        "natural_attraction": {"tourism": "attraction", "natural": "peak"},
        "tourist_attraction": {"tourism": "attraction"},
    }[category]
    if name:
        tags["name"] = name
    return OSMPlace(f"node/{number}", "node", number, name, category, lat, lon, tags)


def database(tmp_path, places, bounds=(72, 18, 74, 20)):
    path = tmp_path / "places.sqlite"
    with closing(sqlite3.connect(path, isolation_level=None)) as connection:
        populate_database(connection, places, "synthetic test", bounds)
    return path


@pytest.fixture(autouse=True)
def isolated_configuration(monkeypatch):
    monkeypatch.delenv(discovery.DATABASE_ENV, raising=False)
    monkeypatch.delenv(discovery.FALLBACK_ENV, raising=False)

    async def no_network(*args):
        pytest.fail("Unexpected Overpass call")

    monkeypatch.setattr(discovery.overpass, "discover_places", no_network)


@pytest.mark.asyncio
async def test_local_discovery_preserves_records_and_filters_corridor(tmp_path, monkeypatch):
    inside = place(1, 72.98, 19.17, name="Mapped fuel")
    cafe = place(2, 72.90, 19.09, "cafe")
    outside = place(3, 72.88, 19.27)  # Inside the bbox, far from the diagonal route.
    path = database(tmp_path, [inside, cafe, outside])
    monkeypatch.setenv(discovery.DATABASE_ENV, str(path))
    monkeypatch.setenv(discovery.FALLBACK_ENV, "true")
    assert await discovery.discover_places(ROUTE) == [inside, cafe]


@pytest.mark.asyncio
async def test_v3_local_discovery_reads_new_category_and_preserves_tags(tmp_path, monkeypatch):
    feature = place(8, 72.98, 19.17, "historical_attraction", "Old fort")
    path = database(tmp_path, [feature])
    monkeypatch.setenv(discovery.DATABASE_ENV, str(path))

    discovered = await discovery.discover_places(ROUTE)

    assert discovered == [feature]
    assert discovered[0].tags == {"tourism": "attraction", "historic": "castle", "name": "Old fort"}


@pytest.mark.asyncio
async def test_successful_empty_query_never_falls_back(tmp_path, monkeypatch):
    path = database(tmp_path, [place(1, 75, 22)])
    monkeypatch.setenv(discovery.DATABASE_ENV, str(path))
    monkeypatch.setenv(discovery.FALLBACK_ENV, "true")
    assert await discovery.discover_places(ROUTE) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("corrupt", [False, True])
async def test_missing_or_corrupt_database_is_unavailable(tmp_path, monkeypatch, corrupt):
    path = tmp_path / "bad.sqlite"
    if corrupt:
        path.write_bytes(b"not a SQLite database")
    monkeypatch.setenv(discovery.DATABASE_ENV, str(path))
    with pytest.raises(discovery.LocalPlacesUnavailableError):
        await discovery.discover_places(ROUTE)
    assert path.exists() is corrupt


@pytest.mark.asyncio
async def test_unconfigured_database_is_unavailable():
    with pytest.raises(discovery.LocalPlacesUnavailableError, match="not configured"):
        await discovery.discover_places(ROUTE)


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_tags", ["{broken", "null", '["fuel"]'])
async def test_invalid_local_record_triggers_enabled_fallback(tmp_path, monkeypatch, bad_tags):
    path = database(tmp_path, [place(1, 72.98, 19.17)])
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("UPDATE places SET tags_json = ?", (bad_tags,))
        connection.commit()
    monkeypatch.setenv(discovery.DATABASE_ENV, str(path))
    monkeypatch.setenv(discovery.FALLBACK_ENV, "true")

    async def fallback(geometry):
        return []

    monkeypatch.setattr(discovery.overpass, "discover_places", fallback)
    assert await discovery.discover_places(ROUTE) == []


@pytest.mark.asyncio
async def test_category_inconsistent_local_record_triggers_enabled_fallback(tmp_path, monkeypatch):
    feature = place(9, 72.98, 19.17, "historical_attraction")
    path = database(tmp_path, [feature])
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("UPDATE places SET category = 'cafe' WHERE stop_id = ?", (feature.stop_id,))
        connection.commit()
    monkeypatch.setenv(discovery.DATABASE_ENV, str(path))
    monkeypatch.setenv(discovery.FALLBACK_ENV, "true")
    calls = []

    async def fallback(geometry):
        calls.append(geometry)
        return []

    monkeypatch.setattr(discovery.overpass, "discover_places", fallback)

    assert await discovery.discover_places(ROUTE) == []
    assert calls == [ROUTE]


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [OverpassUnavailableError("timeout"), OverpassMalformedResponseError("bad")])
async def test_enabled_fallback_preserves_overpass_errors(tmp_path, monkeypatch, error):
    monkeypatch.setenv(discovery.DATABASE_ENV, str(tmp_path / "missing.sqlite"))
    monkeypatch.setenv(discovery.FALLBACK_ENV, "true")
    calls = []

    async def fail(geometry):
        calls.append(geometry)
        raise error

    monkeypatch.setattr(discovery.overpass, "discover_places", fail)
    with pytest.raises(type(error), match=str(error)):
        await discovery.discover_places(ROUTE)
    assert calls == [ROUTE]


@pytest.mark.asyncio
async def test_enabled_fallback_returns_real_overpass_result(tmp_path, monkeypatch):
    monkeypatch.setenv(discovery.DATABASE_ENV, str(tmp_path / "missing.sqlite"))
    monkeypatch.setenv(discovery.FALLBACK_ENV, "1")
    returned = [place(5, 72.98, 19.17)]

    async def fallback(geometry):
        assert geometry == ROUTE
        return returned

    monkeypatch.setattr(discovery.overpass, "discover_places", fallback)
    assert await discovery.discover_places(ROUTE) is returned


@pytest.mark.asyncio
async def test_invalid_route_and_programming_errors_do_not_trigger_fallback(tmp_path, monkeypatch):
    monkeypatch.setenv(discovery.DATABASE_ENV, str(tmp_path / "unused.sqlite"))
    monkeypatch.setenv(discovery.FALLBACK_ENV, "true")
    with pytest.raises(ValueError):
        await discovery.discover_places({"type": "Point", "coordinates": [72, 19]})

    def broken(*args):
        raise RuntimeError("bug")

    monkeypatch.setattr(discovery, "discover_local_places", broken)
    with pytest.raises(RuntimeError, match="bug"):
        await discovery.discover_places(ROUTE)


@pytest.mark.asyncio
@pytest.mark.parametrize("configured", [False, True])
async def test_trip_planning_handles_local_failure_and_empty_success(tmp_path, monkeypatch, configured):
    if configured:
        path = database(tmp_path, [])
    else:
        path = tmp_path / "missing.sqlite"
    monkeypatch.setenv(discovery.DATABASE_ENV, str(path))
    monkeypatch.setenv(discovery.FALLBACK_ENV, "false")

    async def route(*args):
        return {"geometry": ROUTE, "distance_km": 50, "duration_seconds": 3600,
                "duration_minutes": 60, "waypoints": None}

    async def no_table(*args):
        pytest.fail("No station table request expected")

    monkeypatch.setattr(trip_planning, "get_route", route)
    monkeypatch.setattr(trip_planning, "get_route_table", no_table)
    request = TripPlanRequest(origin="Mumbai", destination="Panaji", vehicle={
        "mileage_kmpl": 20, "tank_capacity_l": 50, "current_fuel_l": 10,
    })
    result = await trip_planning.plan_trip(request)
    assert result.places == ()
    assert result.places_discovery_status == ("available" if configured else "unavailable")
    assert result.fuel_calculation.estimated_fuel_required_l == 2.5
    assert any("Place discovery is unavailable" in w for w in result.warnings) == (not configured)
