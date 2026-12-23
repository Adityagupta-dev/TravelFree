"""Geometry conversion helpers for route processing."""

import logging
import math
from time import perf_counter

from pyproj import Transformer
from shapely import intersects, points, transform
from shapely.geometry import LineString, Point, Polygon

from app.places import OSMPlace


logger = logging.getLogger(__name__)


def geojson_to_linestring(geometry: dict) -> LineString:
    """Convert a GeoJSON LineString geometry to a Shapely LineString."""
    if not isinstance(geometry, dict):
        raise ValueError("geometry must be a GeoJSON dictionary")
    if geometry.get("type") != "LineString":
        raise ValueError("geometry type must be 'LineString'")
    if "coordinates" not in geometry:
        raise ValueError("LineString geometry must include coordinates")

    coordinates = geometry["coordinates"]
    if not isinstance(coordinates, list) or not coordinates:
        raise ValueError("LineString coordinates must be a non-empty list")
    if len(coordinates) < 2:
        raise ValueError("LineString must contain at least two coordinate pairs")

    try:
        return LineString(coordinates)
    except (TypeError, ValueError) as exc:
        raise ValueError("LineString coordinates are invalid") from exc


def project_geometry(geometry):
    """Project longitude/latitude geometry to UTM Zone 43N metres."""
    transformer = Transformer.from_crs(
        "EPSG:4326",
        "EPSG:32643",
        always_xy=True,
    )
    return transform(geometry, transformer.transform, interleaved=False)


def create_route_corridor(projected_route, buffer_distance_m=5000) -> Polygon:
    """Buffer a projected route by a distance measured in metres."""
    if (
        isinstance(buffer_distance_m, bool)
        or not isinstance(buffer_distance_m, (int, float))
        or not math.isfinite(buffer_distance_m)
    ):
        raise ValueError("buffer_distance_m must be a finite number")
    if buffer_distance_m < 0:
        raise ValueError("buffer_distance_m must be non-negative")

    return projected_route.buffer(buffer_distance_m)


def _project_place_points(places: list[OSMPlace]):
    """Project all place coordinates with one transformer and one Shapely batch."""
    if not places:
        return points([], [])

    transformer = Transformer.from_crs(
        "EPSG:4326",
        "EPSG:32643",
        always_xy=True,
    )
    longitudes = [place.longitude for place in places]
    latitudes = [place.latitude for place in places]
    geographic_points = points(longitudes, latitudes)
    return transform(
        geographic_points,
        transformer.transform,
        interleaved=False,
    )


def filter_places_near_route(places: list[OSMPlace], corridor: Polygon) -> list[OSMPlace]:
    """Batch-project place points and keep originals intersecting the corridor."""
    input_count = len(places)
    projected_points = points([], [])
    started = perf_counter()
    try:
        projected_points = _project_place_points(places)
    finally:
        logger.info(
            "trip_planning stage=place_projection duration_seconds=%.6f "
            "input_places=%d projected_points=%d",
            perf_counter() - started,
            input_count,
            len(projected_points),
        )

    nearby_places = []
    started = perf_counter()
    try:
        if input_count:
            intersection_mask = intersects(corridor, projected_points)
            nearby_places = [
                place
                for place, is_intersecting in zip(places, intersection_mask)
                if is_intersecting
            ]
    finally:
        logger.info(
            "trip_planning stage=spatial_filtering duration_seconds=%.6f "
            "input_places=%d input_points=%d retained_places=%d",
            perf_counter() - started,
            input_count,
            len(projected_points),
            len(nearby_places),
        )
    return nearby_places


def route_progress_km(projected_route: LineString, station: OSMPlace) -> float:
    """Return the nearest along-route position of a station, in kilometres."""
    if not isinstance(projected_route, LineString):
        raise ValueError("projected_route must be a Shapely LineString")
    if projected_route.is_empty or not math.isfinite(projected_route.length):
        raise ValueError("projected_route must be a non-empty finite LineString")
    if projected_route.length <= 0:
        raise ValueError("projected_route must have positive length")
    if not isinstance(station, OSMPlace):
        raise ValueError("station must be an OSMPlace")

    longitude = station.longitude
    latitude = station.latitude
    for coordinate, label in ((longitude, "longitude"), (latitude, "latitude")):
        if isinstance(coordinate, bool) or not isinstance(coordinate, (int, float)):
            raise ValueError(f"station {label} must be numeric")
        if isinstance(coordinate, float) and not math.isfinite(coordinate):
            raise ValueError(f"station {label} must be finite")

    if not -180 <= longitude <= 180:
        raise ValueError("station longitude must be between -180 and 180")
    if not -90 <= latitude <= 90:
        raise ValueError("station latitude must be between -90 and 90")

    geographic_point = Point(longitude, latitude)
    projected_point = project_geometry(geographic_point)
    return projected_route.project(projected_point) / 1000
