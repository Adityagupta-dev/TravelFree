"""Select local OSM discovery, with an explicitly enabled Overpass fallback."""

import asyncio
from contextlib import closing
from dataclasses import dataclass
import logging
import math
import os
from pathlib import Path
import sqlite3
from typing import Literal

from pyproj import Transformer
from shapely import segmentize, transform

from app import places as overpass
from app.geo import (
    create_route_corridor,
    filter_places_near_route,
    geojson_to_linestring,
    project_geometry,
)
from app.local_places import open_database, query_places_in_bbox, read_extract_bounds
from app.places import OSMPlace, route_bbox

logger = logging.getLogger(__name__)
DATABASE_ENV = "TRAVELFREE_OSM_DATABASE"
FALLBACK_ENV = "TRAVELFREE_OVERPASS_FALLBACK"


class LocalPlacesUnavailableError(Exception):
    """The configured local OSM database cannot be used."""


class LocalPlacesCoverageError(LocalPlacesUnavailableError):
    """The route corridor cannot be established as covered by the extract bounds."""


LocalDiscoveryStatus = Literal[
    "covered_with_results", "covered_empty", "coverage_unavailable", "database_unavailable"
]


@dataclass(frozen=True)
class LocalDiscoveryResult:
    status: LocalDiscoveryStatus
    places: list[OSMPlace]
    reason: str | None = None


def bounds_cover_search_area(extract_bounds, search_bounds) -> bool:
    """Require the entire conservative corridor envelope to be inside the extract."""
    west, south, east, north = extract_bounds
    sw, ss, se, sn = search_bounds
    return west <= sw and south <= ss and east >= se and north >= sn


def _fallback_enabled() -> bool:
    value = os.environ.get(FALLBACK_ENV, "false").strip().lower()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off", ""}:
        return False
    raise ValueError(f"{FALLBACK_ENV} must be a boolean")


def _route_search_area(geometry: dict):
    """Return the projected corridor and a conservative WGS84 search box."""
    _, west, _, east = route_bbox(geometry, padding_degrees=0)
    if east - west > 180:
        raise ValueError("Routes crossing the antimeridian are not supported")
    route = project_geometry(geojson_to_linestring(geometry))
    if route.is_empty or not route.is_valid or not math.isfinite(route.length) or route.length <= 0:
        raise ValueError("Route must have a positive finite projected length")
    corridor = create_route_corridor(route, 5000)
    inverse = Transformer.from_crs("EPSG:32643", "EPSG:4326", always_xy=True)
    geographic = transform(segmentize(corridor, 1000), inverse.transform, interleaved=False)
    west, south, east, north = geographic.bounds
    # Match the conservative margin used by route_segment_bboxes.
    bbox = (west - 0.0001, south - 0.0001, east + 0.0001, north + 0.0001)
    if (not all(math.isfinite(v) for v in bbox)
            or not (-180 <= bbox[0] <= bbox[2] <= 180 and -90 <= bbox[1] <= bbox[3] <= 90)):
        raise ValueError("Route corridor is outside supported geographic bounds")
    return corridor, bbox


def discover_local_places(geometry: dict, database_path: Path) -> LocalDiscoveryResult:
    """Check coverage before querying, then filter candidates to the exact corridor."""
    corridor, bbox = _route_search_area(geometry)
    try:
        with closing(open_database(database_path)) as connection:
            extract_bounds = read_extract_bounds(connection)
            if extract_bounds is None:
                return LocalDiscoveryResult("coverage_unavailable", [], "missing_metadata")
            if not bounds_cover_search_area(extract_bounds, bbox):
                return LocalDiscoveryResult("coverage_unavailable", [], "outside_bounds")
            candidates = query_places_in_bbox(connection, bbox)
    except (OSError, sqlite3.Error, ValueError) as exc:
        logger.warning("Local OSM database failure type=%s", type(exc).__name__)
        return LocalDiscoveryResult("database_unavailable", [], "database_error")
    places = filter_places_near_route(candidates, corridor)
    return LocalDiscoveryResult("covered_with_results" if places else "covered_empty", places)


async def discover_places(geometry: dict) -> list[OSMPlace]:
    """Prefer local data; fall back only on a local provider failure when enabled."""
    try:
        configured = os.environ.get(DATABASE_ENV, "").strip()
        if not configured:
            raise LocalPlacesUnavailableError(f"{DATABASE_ENV} is not configured.")
        result = await asyncio.to_thread(discover_local_places, geometry, Path(configured))
        if result.status in {"covered_with_results", "covered_empty"}:
            return result.places
        if result.status == "coverage_unavailable":
            if result.reason == "missing_metadata":
                raise LocalPlacesCoverageError("Local OSM extract coverage metadata is missing or invalid.")
            raise LocalPlacesCoverageError("The route corridor extends outside the local OSM extract bounds.")
        raise LocalPlacesUnavailableError("Local OSM database is unavailable or invalid.")
    except LocalPlacesUnavailableError as exc:
        logger.warning("Local OSM discovery unavailable: %s", exc)
        if not _fallback_enabled():
            raise
    logger.info("Using explicitly enabled Overpass discovery fallback")
    return await overpass.discover_places(geometry)
