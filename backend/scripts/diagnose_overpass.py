"""Compare one Overpass query at a time using a saved route geometry.

Run from backend with python -m scripts.diagnose_overpass --help.
"""

import argparse
import asyncio
from dataclasses import asdict, dataclass
import json
import math
from pathlib import Path
import sys
from time import perf_counter
from typing import Literal
from urllib.parse import urlsplit

import httpx
from pyproj import Geod, Transformer
from shapely import transform
from shapely.ops import substring

from app.geo import geojson_to_linestring, project_geometry, route_segment_bboxes
from app.places import (
    OVERPASS_TIMEOUT_SECONDS,
    OVERPASS_URL,
    OverpassMalformedResponseError,
    build_overpass_query,
    get_overpass_elements,
    parse_overpass_response,
    route_bbox,
)

QueryMode = Literal["current", "fuel-only"]
SpatialMode = Literal["bbox", "around", "small-bbox"]
# Local diagnostic safeguard, not a published Overpass server limit.
MAX_AROUND_COORDINATES = 100


@dataclass
class DiagnosticResult:
    mode: QueryMode
    bbox_width_degrees: float
    bbox_height_degrees: float
    query_characters: int
    spatial_mode: SpatialMode = "bbox"
    segment_length_km: float = 60.0
    simplification_tolerance_m: float = 100.0
    around_radius_m: int = 5150
    simplified_coordinate_count: int | None = None
    request_duration_seconds: float = 0.0
    headers_seconds: float | None = None
    body_seconds: float | None = None
    http_status: int | None = None
    exception_class: str | None = None
    returned_elements: int | None = None
    parsed_fuel_stations: int | None = None


def validate_endpoint(endpoint: str) -> str:
    """Accept an HTTP(S) interpreter URL without credentials or URL parameters."""
    error = "Endpoint must be an HTTP(S) URL without credentials, query or fragment"
    if not isinstance(endpoint, str) or any(
        char.isspace() or ord(char) < 32 or ord(char) == 127 for char in endpoint
    ) or any(char in endpoint for char in ("?", "#", "\\")):
        raise ValueError(error)
    try:
        parts = urlsplit(endpoint)
        port = parts.port  # Accessing this validates the port.
        if (
            parts.scheme.lower() not in ("http", "https")
            or not parts.hostname
            or parts.username is not None
            or parts.password is not None
            or (port is not None and port == 0)
        ):
            raise ValueError(error)
        httpx.URL(endpoint)
    except (ValueError, httpx.InvalidURL):
        raise ValueError(error) from None
    return endpoint


def _endpoint_argument(value: str) -> str:
    try:
        return validate_endpoint(value)
    except ValueError:
        raise argparse.ArgumentTypeError(
            "Expected an HTTP(S) URL without credentials, query or fragment"
        ) from None


def _segment_length_argument(value: str) -> float:
    """Validate kilometres before converting them to projected metres."""
    try:
        length = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError("Segment length must be a positive finite number") from None
    if length <= 0 or not math.isfinite(length * 1000):
        raise argparse.ArgumentTypeError("Segment length must be a positive finite number")
    return length


def _tolerance_argument(value: str) -> float:
    try:
        tolerance = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError("Tolerance must be a finite non-negative number") from None
    if not math.isfinite(tolerance) or tolerance < 0:
        raise argparse.ArgumentTypeError("Tolerance must be a finite non-negative number")
    return tolerance


def _radius_argument(value: str) -> int:
    try:
        radius = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("Radius must be a positive integer in metres") from None
    if radius <= 0:
        raise argparse.ArgumentTypeError("Radius must be a positive integer in metres")
    return radius


def small_bbox_from_geometry(geometry: dict) -> tuple[float, float, float, float]:
    """Build an approximately 2 km square around the first route coordinate."""
    route_bbox(geometry, padding_degrees=0)  # Validate GeoJSON and lon/lat values.
    lon, lat = geometry["coordinates"][0][:2]
    geod = Geod(ellps="WGS84")
    _, north, _ = geod.fwd(lon, lat, 0, 1000)
    east, _, _ = geod.fwd(lon, lat, 90, 1000)
    _, south, _ = geod.fwd(lon, lat, 180, 1000)
    west, _, _ = geod.fwd(lon, lat, 270, 1000)
    if not (south < lat < north and west < lon < east):
        raise ValueError("Small bounding box crosses a pole or the antimeridian")
    bbox = (south, west, north, east)
    build_overpass_query(bbox)  # Validate the resulting Overpass bounds.
    return bbox


def simplified_first_segment(
    geometry: dict, segment_count: int, tolerance_m: float
) -> list[tuple[float, float]]:
    """Return lon/lat vertices for the first distance-based projected segment.

    segment_count must come from route_segment_bboxes for the same geometry.
    The local limit is checked after simplification.
    """
    if (isinstance(segment_count, bool) or not isinstance(segment_count, int)
            or segment_count < 1):
        raise ValueError("segment_count must be positive")
    if (isinstance(tolerance_m, bool) or not isinstance(tolerance_m, (int, float))
            or not math.isfinite(tolerance_m) or tolerance_m < 0):
        raise ValueError("tolerance must be finite and non-negative")
    route = project_geometry(geojson_to_linestring(geometry))
    if route.is_empty or not math.isfinite(route.length) or route.length <= 0:
        raise ValueError("Route must have positive finite length")
    first = substring(route, 0, route.length / segment_count)
    simplified = first.simplify(tolerance_m, preserve_topology=False)
    inverse = Transformer.from_crs("EPSG:32643", "EPSG:4326", always_xy=True)
    geographic = transform(simplified, inverse.transform, interleaved=False)
    coordinates = [(x, y) for x, y in geographic.coords]
    _validate_around_coordinates(coordinates)
    return coordinates


def _validate_around_coordinates(coordinates: list[tuple[float, float]]) -> None:
    if not isinstance(coordinates, (list, tuple)) or not 2 <= len(coordinates) <= MAX_AROUND_COORDINATES:
        raise ValueError(f"around requires 2 to {MAX_AROUND_COORDINATES} coordinates")
    for pair in coordinates:
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            raise ValueError("Each around coordinate must contain longitude and latitude")
        lon, lat = pair
        if (any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in pair)
                or not -180 <= lon <= 180 or not -90 <= lat <= 90):
            raise ValueError("Invalid around coordinate")
    if len({(f"{lon:.6f}", f"{lat:.6f}") for lon, lat in coordinates}) < 2:
        raise ValueError("around requires two distinct coordinates at six decimal places")


def build_around_query(
    coordinates: list[tuple[float, float]], mode: QueryMode, radius_m: int
) -> str:
    """Build a polyline around query from longitude/latitude input."""
    _validate_around_coordinates(coordinates)
    if isinstance(radius_m, bool) or not isinstance(radius_m, int) or radius_m <= 0:
        raise ValueError("radius must be a positive integer")
    pairs = ",".join(f"{lat:.6f},{lon:.6f}" for lon, lat in coordinates)
    spatial = f"(around:{radius_m},{pairs})"
    fuel = f'nwr["amenity"="fuel"]{spatial};'
    if mode == "fuel-only":
        body = fuel
    elif mode == "current":
        body = (
            f'(\n  {fuel}\n'
            f'  nwr["amenity"~"^(restaurant|cafe)$"]{spatial};\n'
            f'  nwr["tourism"="viewpoint"]{spatial};\n);'
        )
    else:
        raise ValueError("Unknown query mode")
    return f"[out:json][timeout:25];\n{body}\nout center tags;"


def build_diagnostic_query(
    bbox: tuple[float, float, float, float], mode: QueryMode
) -> str:
    """Use the production builder and retain its fuel clause for the comparison."""
    query = build_overpass_query(bbox)
    if mode == "current":
        return query
    if mode != "fuel-only":
        raise ValueError("Unknown query mode")
    lines = query.splitlines()
    fuel_clause = next(line for line in lines if line.startswith('  nwr["amenity"="fuel"]'))
    return "\n".join((lines[0], lines[1], fuel_clause, lines[-2], lines[-1]))


async def run_diagnostic(
    bbox: tuple[float, float, float, float],
    mode: QueryMode,
    *,
    endpoint: str = OVERPASS_URL,
    spatial_mode: SpatialMode = "bbox",
    segment_length_km: float = 60.0,
    simplification_tolerance_m: float = 100.0,
    around_radius_m: int = 5150,
    around_coordinates: list[tuple[float, float]] | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> DiagnosticResult:
    """Make one request; retain only counts, timings and the exception class."""
    endpoint = validate_endpoint(endpoint)
    if spatial_mode in ("bbox", "small-bbox"):
        if spatial_mode == "small-bbox" and mode != "fuel-only":
            raise ValueError("small-bbox requires fuel-only mode")
        query = build_diagnostic_query(bbox, mode)
    elif spatial_mode == "around":
        query = build_around_query(around_coordinates, mode, around_radius_m)
    else:
        raise ValueError("Unknown spatial mode")
    south, west, north, east = bbox
    result = DiagnosticResult(
        mode, east - west, north - south, len(query),
        spatial_mode=spatial_mode, segment_length_km=segment_length_km,
        simplification_tolerance_m=simplification_tolerance_m,
        around_radius_m=around_radius_m,
        simplified_coordinate_count=len(around_coordinates) if spatial_mode == "around" else None,
    )
    started = perf_counter()
    try:
        async with httpx.AsyncClient(
            timeout=OVERPASS_TIMEOUT_SECONDS,
            headers={
                "User-Agent": "TravelFree/0.1 (contact: gaditya.dev03@gmail.com)",
                "Accept": "application/json",
            },
            transport=transport,
        ) as client:
            # Streaming separates header arrival from body download. The POST
            # URL, content, headers and timeout match the production client.
            async with client.stream("POST", endpoint, content=query) as response:
                result.headers_seconds = perf_counter() - started
                result.http_status = response.status_code
                body_started = perf_counter()
                try:
                    await response.aread()
                finally:
                    result.body_seconds = perf_counter() - body_started
                response.raise_for_status()
        result.request_duration_seconds = perf_counter() - started
        payload = response.json()
        elements = get_overpass_elements(payload)
        places = parse_overpass_response(payload)
        result.returned_elements = len(elements)
        result.parsed_fuel_stations = sum(place.category == "fuel" for place in places)
    except (httpx.HTTPError, ValueError, OverpassMalformedResponseError) as exc:
        result.exception_class = type(exc).__name__
        if result.request_duration_seconds == 0:
            result.request_duration_seconds = perf_counter() - started
    return result


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", required=True, choices=("current", "fuel-only"))
    parser.add_argument(
        "--endpoint", type=_endpoint_argument, default=OVERPASS_URL,
        help="Overpass interpreter URL for this run only (default: FOSSGIS)",
    )
    parser.add_argument(
        "--segment-length-km", type=_segment_length_argument, default=60.0,
        help="Target segment length in kilometres (default: 60)",
    )
    parser.add_argument(
        "--spatial-mode", choices=("bbox", "around", "small-bbox"), default="bbox",
        help="Spatial filter for this diagnostic (default: bbox)",
    )
    parser.add_argument(
        "--simplification-tolerance-m", type=_tolerance_argument, default=100.0,
        help="Projected simplification tolerance in metres (default: 100)",
    )
    parser.add_argument(
        "--around-radius-m", type=_radius_argument, default=5150,
        help="Around radius in metres (default: 5150); around accepts at most 100 coordinates",
    )
    parser.add_argument(
        "--geometry-file", required=True, type=Path,
        help="Local JSON containing a GeoJSON LineString or a route with a geometry field",
    )
    args = parser.parse_args(argv)
    if args.spatial_mode == "small-bbox" and args.mode != "fuel-only":
        parser.error("small-bbox requires --mode fuel-only")
    return args


def main() -> int:
    args = parse_args()
    try:
        data = json.loads(args.geometry_file.read_text(encoding="utf-8-sig"))
        geometry = data.get("geometry", data)
        around_coordinates = None
        if args.spatial_mode == "small-bbox":
            bbox = small_bbox_from_geometry(geometry)
        else:
            boxes = route_segment_bboxes(
                geometry, segment_length_m=args.segment_length_km * 1000
            )
            bbox = boxes[0]
            if args.spatial_mode == "around":
                around_coordinates = simplified_first_segment(
                    geometry, len(boxes), args.simplification_tolerance_m
                )
    except ValueError as exc:
        print(f"Invalid route or around configuration: {exc}", file=sys.stderr)
        return 2
    except (OSError, TypeError, AttributeError, IndexError):
        print("Could not read a valid route geometry from the local file", file=sys.stderr)
        return 2
    result = asyncio.run(run_diagnostic(
        bbox, args.mode, endpoint=args.endpoint, spatial_mode=args.spatial_mode,
        segment_length_km=args.segment_length_km,
        simplification_tolerance_m=args.simplification_tolerance_m,
        around_radius_m=args.around_radius_m, around_coordinates=around_coordinates,
    ))
    print(json.dumps(asdict(result), indent=2))
    return 1 if result.exception_class else 0


if __name__ == "__main__":
    raise SystemExit(main())
