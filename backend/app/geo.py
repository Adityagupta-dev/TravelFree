"""Geometry conversion helpers for route processing."""

import logging
import math
from time import perf_counter

from pyproj import Transformer
from shapely import intersects, line_locate_point, points, segmentize, transform
from shapely.geometry import LineString, Point, Polygon
from shapely.ops import substring

from app.places import OSMPlace, route_bbox
from app.performance import measure_stage


logger = logging.getLogger(__name__)


def validate_coordinate(name: str, coordinate: tuple[float, float] | list[float]) -> tuple[float, float]:
    """Validate and return one OSRM longitude/latitude coordinate pair."""
    if not isinstance(coordinate, (tuple, list)) or len(coordinate) != 2:
        raise ValueError(f"{name} must contain longitude and latitude")

    longitude, latitude = coordinate
    for value, axis in ((longitude, "longitude"), (latitude, "latitude")):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{name} {axis} must be numeric")
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError(f"{name} {axis} must be finite")

    if not -180 <= longitude <= 180:
        raise ValueError(f"{name} longitude must be between -180 and 180")
    if not -90 <= latitude <= 90:
        raise ValueError(f"{name} latitude must be between -90 and 90")
    return float(longitude), float(latitude)


def validate_route_geometry(geometry: dict) -> None:
    """Reject malformed route data before discovery or projection."""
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

    for pair in coordinates:
        validate_coordinate("route position", pair)


def geojson_to_linestring(geometry: dict) -> LineString:
    validate_route_geometry(geometry)
    try:
        return LineString(geometry["coordinates"])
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


def route_segment_bboxes(
    geometry: dict, segment_length_m: float = 60_000, buffer_distance_m: float = 5_000
) -> list[tuple[float, float, float, float]]:
    """Return Overpass boxes for distance-based segments of the route.

    Boxes conservatively enclose the metric buffers. The small geographic
    margin accounts for rounding and inverse-projection edge curvature.
    """
    for value, label in ((segment_length_m, "segment_length_m"),
                         (buffer_distance_m, "buffer_distance_m")):
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or (isinstance(value, float) and not math.isfinite(value))):
            raise ValueError(f"{label} must be a finite number")
    if segment_length_m <= 0 or buffer_distance_m <= 0:
        raise ValueError("segment length and buffer distance must be positive")

    try:
        _, west, _, east = route_bbox(geometry, padding_degrees=0)
    except OverflowError as exc:
        raise ValueError("route coordinates must be finite numbers") from exc
    if east - west > 180:
        raise ValueError("routes crossing the antimeridian are not supported")

    projected = project_geometry(geojson_to_linestring(geometry))
    length = projected.length
    if projected.is_empty or not projected.is_valid or not math.isfinite(length) or length <= 0:
        raise ValueError("route must have a positive, finite projected length")
    if length / segment_length_m > 1000:
        raise ValueError("route requires too many segments")
    count = math.ceil(length / segment_length_m)

    inverse = Transformer.from_crs("EPSG:32643", "EPSG:4326", always_xy=True)
    boxes = []
    for index in range(count):
        start = length * index / count
        end = length * (index + 1) / count
        segment = substring(projected, start, end)
        buffered = create_route_corridor(segment, buffer_distance_m)
        # Densify straight metric edges before inverse projection.
        geographic = transform(segmentize(buffered, 1000), inverse.transform, interleaved=False)
        west, south, east, north = geographic.bounds
        if not all(math.isfinite(value) for value in (west, south, east, north)):
            raise ValueError("route buffer cannot be transformed to geographic coordinates")
        margin = 0.0001
        bbox = (south - margin, west - margin, north + margin, east + margin)
        if not (-90 <= bbox[0] <= bbox[2] <= 90 and -180 <= bbox[1] <= bbox[3] <= 180):
            raise ValueError("route buffer is outside supported geographic bounds")
        boxes.append(bbox)
    return boxes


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


@measure_stage("corridor_filtering")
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


def batch_route_progress_km(geometry: dict, places: list[OSMPlace]) -> list[float]:
    """Locate places along a GeoJSON route, returning kilometres in input order."""
    if not places:
        return []

    longitudes = []
    latitudes = []
    for place in places:
        if not isinstance(place, OSMPlace):
            raise ValueError("station must be an OSMPlace")
        for value, label, limit in (
            (place.longitude, "longitude", 180),
            (place.latitude, "latitude", 90),
        ):
            if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or not -limit <= value <= limit):
                raise ValueError(f"station {label} must be a finite number in range")
        longitudes.append(place.longitude)
        latitudes.append(place.latitude)

    route = geojson_to_linestring(geometry)
    transformer = Transformer.from_crs("EPSG:4326", "EPSG:32643", always_xy=True)
    with measure_stage("response_selection_route_projection"):
        projected_route = transform(route, transformer.transform, interleaved=False)
    if (projected_route.is_empty or not math.isfinite(projected_route.length)
            or projected_route.length <= 0):
        raise ValueError("route must have a positive finite projected length")

    with measure_stage("response_selection_point_projection"):
        projected_points = transform(
            points(longitudes, latitudes), transformer.transform, interleaved=False,
        )
    with measure_stage("response_selection_progress"):
        distances_m = line_locate_point(projected_route, projected_points)
        if not all(math.isfinite(distance) for distance in distances_m):
            raise ValueError("station cannot be projected onto the route")
        return [float(distance) / 1000 for distance in distances_m]
