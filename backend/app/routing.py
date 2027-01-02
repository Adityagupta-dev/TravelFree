"""OSRM driving route retrieval and demo-location resolution."""

import logging
import math
from dataclasses import dataclass
from decimal import Decimal

import httpx
from pyproj import Geod

from app.geo import validate_coordinate as _validate_coordinate, validate_route_geometry
from app.schemas import CombinedRouteGeometry


logger = logging.getLogger(__name__)

OSRM_URL = "https://router.project-osrm.org/route/v1/driving"
OSRM_TABLE_URL = "https://router.project-osrm.org/table/v1/driving"
TIMEOUT_SECONDS = 10.0
# Shared by itinerary Table selection and independent ordered route replay.
MAX_ORDERED_SNAP_M = 150.0
_GEOD = Geod(ellps="WGS84")

# Coordinates use OSRM's longitude,latitude order.
LOCATIONS = {
    "mumbai": (72.8777, 19.0760),
    "panaji": (73.8278, 15.4909),
}


class UnsupportedLocationError(ValueError):
    pass


class RoutingError(Exception):
    """Base class for route provider failures."""


class RoutingUnavailableError(RoutingError):
    pass


class RoutingMalformedResponseError(RoutingError):
    pass


@dataclass(frozen=True)
class RouteViaStopResult:
    distance_km: float
    duration_seconds: float
    origin_to_station_distance_km: float
    origin_to_station_duration_seconds: float
    station_to_destination_distance_km: float
    station_to_destination_duration_seconds: float
    origin_input_location: tuple[float, float]
    origin_snapped_location: tuple[float, float]
    origin_snap_distance_m: float
    station_input_location: tuple[float, float]
    station_snapped_location: tuple[float, float]
    station_snap_distance_m: float
    destination_input_location: tuple[float, float]
    destination_snapped_location: tuple[float, float]
    destination_snap_distance_m: float


@dataclass(frozen=True)
class RouteTableWaypoint:
    location: tuple[float, float]
    snap_distance_m: float | None


@dataclass(frozen=True)
class RouteTableResult:
    """Validated OSRM table values; null cells remain None."""

    distances_km: tuple[tuple[float | None, ...], ...]
    durations_seconds: tuple[tuple[float | None, ...], ...]
    sources: tuple[RouteTableWaypoint, ...]
    destinations: tuple[RouteTableWaypoint, ...]


def resolve_location(name: str) -> tuple[float, float]:
    key = name.strip().casefold()
    aliases = {
        "mumbai": "mumbai", "mumbai, india": "mumbai",
        "panaji": "panaji", "panaji, goa": "panaji",
        "panaji, goa, india": "panaji",
    }
    canonical = aliases.get(key)
    if canonical is None:
        raise UnsupportedLocationError(
            f"Unsupported location '{name}'. Day 1 supports Mumbai and Panaji only."
        )
    return LOCATIONS[canonical]


def _metres_to_km(metres: float) -> float:
    # Shift the decimal point before rounding to a kilometre float. Binary
    # division can turn 70000.3 m into 70.00030000000001 km at exact reserve.
    return float(Decimal(str(metres)).scaleb(-3))


async def get_route(origin: str, destination: str) -> dict:
    start = resolve_location(origin)
    end = resolve_location(destination)
    coordinates = f"{start[0]},{start[1]};{end[0]},{end[1]}"
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT_SECONDS) as client:
            response = await client.get(
                f"{OSRM_URL}/{coordinates}",
                params={"overview": "full", "geometries": "geojson"},
            )
            response.raise_for_status()
    except httpx.TimeoutException as exc:
        logger.warning("OSRM route request timed out (%s).", type(exc).__name__)
        raise RoutingUnavailableError("OSRM route request timed out.") from exc
    except httpx.HTTPStatusError as exc:
        logger.warning("OSRM returned HTTP status %s.", exc.response.status_code)
        raise RoutingUnavailableError(
            f"OSRM route service is unavailable (HTTP {exc.response.status_code})."
        ) from exc
    except httpx.RequestError as exc:
        logger.warning("OSRM request failed (%s)", type(exc).__name__)
        raise RoutingUnavailableError(
            f"OSRM route service is unavailable ({type(exc).__name__})."
        ) from exc

    try:
        payload = response.json()
        route = payload["routes"][0]
        if any(type(route[k]) not in (float, int) for k in ("distance", "duration")):
            raise ValueError("Expected numeric route measurements")
        distance_m = float(route["distance"])
        duration_s = float(route["duration"])
        geometry = route["geometry"]
        if (
            not math.isfinite(distance_m)
            or not math.isfinite(duration_s)
            or distance_m < 0
            or duration_s < 0
            or geometry.get("type") != "LineString"
        ):
            raise ValueError("invalid route values or geometry")
        validate_route_geometry(geometry)
    except (ValueError, TypeError, KeyError, IndexError, AttributeError, OverflowError) as exc:
        raise RoutingMalformedResponseError("OSRM returned a malformed route response.") from exc

    return {
        "distance_km": _metres_to_km(distance_m),
        "duration_minutes": duration_s / 60,
        "duration_seconds": duration_s,
        "geometry": geometry,
        # Retained for internal diagnostics. The API response model omits this
        # undeclared field, so the public endpoint response shape is unchanged.
        "waypoints": payload.get("waypoints"),
    }


def _parse_waypoint(waypoint: dict, name: str) -> tuple[tuple[float, float], float]:
    """Validate an OSRM waypoint and return snapped lon/lat and distance metres."""
    if not isinstance(waypoint, dict):
        raise ValueError(f"{name} waypoint must be an object")

    snap_distance_m = waypoint["distance"]
    if isinstance(snap_distance_m, bool) or not isinstance(snap_distance_m, (int, float)):
        raise ValueError(f"{name} waypoint distance must be numeric")
    if isinstance(snap_distance_m, float) and not math.isfinite(snap_distance_m):
        raise ValueError(f"{name} waypoint distance must be finite")
    if snap_distance_m < 0:
        raise ValueError(f"{name} waypoint distance must be non-negative")
    snap_distance_m = float(snap_distance_m)
    if not math.isfinite(snap_distance_m):
        raise ValueError(f"{name} waypoint distance must be finite")

    snapped_location = _validate_coordinate(
        f"{name} snapped location", waypoint["location"]
    )
    return snapped_location, snap_distance_m


def _parse_table_cell(value, label: str, *, metres_to_km: bool = False) -> float | None:
    """Validate an OSRM matrix cell, preserving null as unavailable data."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be numeric or null")
    try:
        number = float(value)
    except (OverflowError, ValueError) as exc:
        raise ValueError(f"{label} must be finite") from exc
    if not math.isfinite(number) or number < 0:
        raise ValueError(f"{label} must be finite and non-negative")
    if metres_to_km:
        number = _metres_to_km(number)
    return number


def _parse_table_waypoints(
    value, expected_count: int, label: str
) -> tuple[RouteTableWaypoint, ...]:
    if not isinstance(value, list) or len(value) != expected_count:
        raise ValueError(f"{label} must contain {expected_count} waypoint objects")
    waypoints = []
    for index, waypoint in enumerate(value):
        if not isinstance(waypoint, dict):
            raise ValueError(f"{label}[{index}] must be an object")
        location = _validate_coordinate(
            f"{label}[{index}] location", waypoint.get("location")
        )
        snap_distance = _parse_table_cell(
            waypoint.get("distance"), f"{label}[{index}] distance"
        )
        waypoints.append(RouteTableWaypoint(location, snap_distance))
    return tuple(waypoints)


def parse_route_table_response(
    payload: dict,
    *,
    source_count: int,
    destination_count: int,
) -> RouteTableResult:
    """Validate and normalize one rectangular OSRM Table response."""
    for count, label in (
        (source_count, "source_count"),
        (destination_count, "destination_count"),
    ):
        if isinstance(count, bool) or not isinstance(count, int) or count <= 0:
            raise ValueError(f"{label} must be a positive integer")
    if not isinstance(payload, dict):
        raise RoutingMalformedResponseError("OSRM Table response must be an object.")
    code = payload.get("code")
    if not isinstance(code, str) or not code:
        raise RoutingMalformedResponseError("OSRM Table response has no valid code.")
    if code != "Ok":
        raise RoutingUnavailableError(f"OSRM Table service returned {code}.")

    try:
        def parse_matrix(key: str, *, metres_to_km: bool):
            matrix = payload[key]
            if not isinstance(matrix, list) or len(matrix) != source_count:
                raise ValueError(
                    f"{key} must contain exactly {source_count} source rows"
                )
            rows = []
            for row_index, row in enumerate(matrix):
                if not isinstance(row, list) or len(row) != destination_count:
                    raise ValueError(
                        f"{key}[{row_index}] must contain exactly "
                        f"{destination_count} destination cells"
                    )
                rows.append(tuple(
                    _parse_table_cell(
                        cell,
                        f"{key}[{row_index}] cell",
                        metres_to_km=metres_to_km,
                    )
                    for cell in row
                ))
            return tuple(rows)

        distances_km = parse_matrix("distances", metres_to_km=True)
        durations_seconds = parse_matrix("durations", metres_to_km=False)
        sources = _parse_table_waypoints(payload["sources"], source_count, "sources")
        destinations = _parse_table_waypoints(
            payload["destinations"], destination_count, "destinations"
        )
    except (ValueError, TypeError, KeyError, IndexError, OverflowError) as exc:
        raise RoutingMalformedResponseError(
            "OSRM returned a malformed Table response."
        ) from exc

    return RouteTableResult(
        distances_km=distances_km,
        durations_seconds=durations_seconds,
        sources=sources,
        destinations=destinations,
    )


async def get_route_table(
    coordinates: list[tuple[float, float]],
    sources: list[int],
    destinations: list[int],
) -> RouteTableResult:
    """Request a distance and duration matrix from OSRM's driving Table API."""
    if not isinstance(coordinates, list) or len(coordinates) < 2:
        raise ValueError("coordinates must contain at least two locations")
    normalized_coordinates = [
        _validate_coordinate(f"coordinate[{index}]", coordinate)
        for index, coordinate in enumerate(coordinates)
    ]

    def validate_indices(indices, name: str) -> list[int]:
        if not isinstance(indices, list) or not indices:
            raise ValueError(f"{name} must be a non-empty list")
        for index in indices:
            if isinstance(index, bool) or not isinstance(index, int):
                raise ValueError(f"{name} must contain integer indices")
            if index < 0 or index >= len(normalized_coordinates):
                raise ValueError(f"{name} contains an out-of-range index")
        return indices

    source_indices = validate_indices(sources, "sources")
    destination_indices = validate_indices(destinations, "destinations")
    coordinate_path = ";".join(
        f"{longitude},{latitude}" for longitude, latitude in normalized_coordinates
    )
    params = {
        "sources": ";".join(str(index) for index in source_indices),
        "destinations": ";".join(str(index) for index in destination_indices),
        "annotations": "distance,duration",
    }

    try:
        async with httpx.AsyncClient(timeout=TIMEOUT_SECONDS) as client:
            response = await client.get(
                f"{OSRM_TABLE_URL}/{coordinate_path}", params=params
            )
            response.raise_for_status()
    except httpx.TimeoutException as exc:
        logger.warning("OSRM Table request timed out (%s).", type(exc).__name__)
        raise RoutingUnavailableError("OSRM Table request timed out.") from exc
    except httpx.HTTPStatusError as exc:
        logger.warning("OSRM Table returned HTTP status %s.", exc.response.status_code)
        raise RoutingUnavailableError(
            f"OSRM Table service is unavailable (HTTP {exc.response.status_code})."
        ) from exc
    except httpx.RequestError as exc:
        logger.warning("OSRM Table request failed (%s)", type(exc).__name__)
        raise RoutingUnavailableError(
            f"OSRM Table service is unavailable ({type(exc).__name__})."
        ) from exc

    try:
        payload = response.json()
    except ValueError as exc:
        raise RoutingMalformedResponseError(
            "OSRM Table returned invalid JSON."
        ) from exc
    return parse_route_table_response(
        payload,
        source_count=len(source_indices),
        destination_count=len(destination_indices),
    )


def _parse_leg(leg: dict, name: str) -> tuple[float, float]:
    """Validate one OSRM leg and return distance km and duration seconds."""
    if not isinstance(leg, dict):
        raise ValueError(f"{name} leg must be an object")

    distance_m = leg["distance"]
    duration_seconds = leg["duration"]
    for value, label in ((distance_m, "distance"), (duration_seconds, "duration")):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{name} leg {label} must be numeric")
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError(f"{name} leg {label} must be finite")
        if value < 0:
            raise ValueError(f"{name} leg {label} must be non-negative")

    distance_km = _metres_to_km(float(distance_m))
    duration_seconds = float(duration_seconds)
    if not math.isfinite(distance_km) or not math.isfinite(duration_seconds):
        raise ValueError(f"{name} leg distance and duration must be finite")
    return distance_km, duration_seconds


def trusted_road_snap(
    requested: tuple[float, float], snapped: tuple[float, float], reported_m: float | None,
) -> bool:
    """Check a parsed waypoint against its original longitude/latitude pair."""
    if reported_m is None or not 0 <= reported_m <= MAX_ORDERED_SNAP_M:
        return False
    _, _, actual_m = _GEOD.inv(*requested, *snapped)
    # Allow coordinate rounding and spherical vs ellipsoidal distances.
    return actual_m <= MAX_ORDERED_SNAP_M and math.isclose(
        actual_m, reported_m, rel_tol=0.01, abs_tol=2.0,
    )


@dataclass(frozen=True)
class OrderedRoute:
    distances_km: tuple[float, ...]
    duration_seconds: float
    geometry: CombinedRouteGeometry


def _check_ordered_geometry(
    geometry: CombinedRouteGeometry, snaps: list[tuple[float, float]], distances_km: tuple[float, ...],
) -> None:
    """Check full overview lengths without substituting them for OSRM driving distances."""
    line = geometry.coordinates

    def near(a, b):
        # Avoid a geodesic calculation for every vertex on long routes.
        return abs(a[1] - b[1]) < 0.0001 and _GEOD.inv(*a, *b)[2] <= 2.0

    if not near(line[0], snaps[0]) or not near(line[-1], snaps[-1]):
        raise ValueError("Combined geometry endpoints disagree with waypoints")
    # Allow for rounded vertices and OSRM's spherical vs WGS84 distances.
    def tolerance(metres: float) -> float:
        return max(2.0, 0.01 * metres)

    index = 0
    total_m = 0.0
    for i, distance in enumerate(distances_km):
        expected = distance * 1000
        limit = tolerance(expected)
        if _GEOD.inv(*snaps[i], *snaps[i + 1])[2] > expected + limit:
            raise ValueError("Driving leg shorter than waypoint separation")
        # A route can pass the same location repeatedly. Match each visit at
        # its measured distance, consuming the entire line on the final leg.
        length = 0.0
        final = i == len(distances_km) - 1
        while True:
            if (abs(length - expected) <= limit and (not final or index == len(line) - 1)
                    and near(line[index], snaps[i + 1])):
                break
            if index == len(line) - 1 or length > expected + limit:
                raise ValueError("Combined geometry disagrees with ordered leg")
            length += _GEOD.inv(*line[index], *line[index + 1])[2]
            index += 1
        total_m += length
    expected_total = math.fsum(distances_km) * 1000
    if abs(total_m - expected_total) > tolerance(expected_total):
        raise ValueError("Inconsistent combined geometry length")


async def get_ordered_route(
    coordinates: list[tuple[float, float]],
) -> OrderedRoute:
    """Keep geometry, driving time and fuel replay legs from one ordered OSRM route."""
    if len(coordinates) < 2:
        raise ValueError("An ordered route requires at least two coordinates")
    points = [_validate_coordinate("route position", point) for point in coordinates]
    path = ";".join(f"{lon},{lat}" for lon, lat in points)
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT_SECONDS) as client:
            response = await client.get(
                f"{OSRM_URL}/{path}",
                params={"overview": "full", "geometries": "geojson", "alternatives": "false", "steps": "false"},
            )
            response.raise_for_status()
    except (httpx.HTTPError, OSError) as exc:
        raise RoutingUnavailableError("OSRM combined route unavailable.") from exc

    try:
        data = response.json()
        if not isinstance(data, dict) or data.get("code") != "Ok":
            raise ValueError("No usable driving route")
        routes, waypoints = data["routes"], data["waypoints"]
        if not isinstance(routes, list) or len(routes) != 1:
            raise ValueError("Expected one ordered route")
        if not isinstance(waypoints, list) or len(waypoints) != len(points):
            raise ValueError("Incomplete waypoint list")
        snaps = []
        for index, waypoint in enumerate(waypoints):
            snapped, reported_m = _parse_waypoint(waypoint, str(index))
            if not trusted_road_snap(points[index], snapped, reported_m):
                raise ValueError("Untrusted ordered waypoint snap")
            snaps.append(snapped)
        legs = routes[0]["legs"]
        if not isinstance(legs, list) or len(legs) != len(points) - 1:
            raise ValueError("Incomplete leg list")
        distances, durations = zip(*(_parse_leg(leg, str(i)) for i, leg in enumerate(legs)))
        total, duration = _parse_leg(routes[0], "total")
        # Allow zero-time transitions at the same snapped road location.
        if (duration == 0 and total > 0.002) or any(
            seconds == 0 and km > 0.002 for km, seconds in zip(distances, durations)
        ):
            raise ValueError("Nontrivial driving distance without driving time")
        # OSRM rounds individual legs and route totals separately to decimetres.
        if not math.isclose(math.fsum(distances), total, rel_tol=0, abs_tol=0.0001 * len(points)):
            raise ValueError("Inconsistent route distance")
        if not math.isclose(math.fsum(durations), duration, rel_tol=0, abs_tol=0.1 * len(points)):
            raise ValueError("Inconsistent route duration")
        geometry = CombinedRouteGeometry.model_validate(routes[0]["geometry"])
        _check_ordered_geometry(geometry, snaps, distances)
        return OrderedRoute(distances, duration, geometry)
    except (ValueError, TypeError, KeyError, IndexError, OverflowError) as exc:
        raise RoutingMalformedResponseError("OSRM returned an invalid combined route.") from exc


async def get_route_distance_via_stop(
    origin: tuple[float, float],
    stop: tuple[float, float],
    destination: tuple[float, float],
) -> RouteViaStopResult:
    """Return total route distance plus input and snapped waypoint details."""
    origin_coordinate = _validate_coordinate("origin", origin)
    stop_coordinate = _validate_coordinate("stop", stop)
    destination_coordinate = _validate_coordinate("destination", destination)
    coordinates = ";".join(
        f"{longitude},{latitude}"
        for longitude, latitude in (
            origin_coordinate,
            stop_coordinate,
            destination_coordinate,
        )
    )

    try:
        async with httpx.AsyncClient(timeout=TIMEOUT_SECONDS) as client:
            response = await client.get(
                f"{OSRM_URL}/{coordinates}",
                params={"overview": "full", "geometries": "geojson"},
            )
            response.raise_for_status()
    except httpx.TimeoutException as exc:
        logger.warning("OSRM route request timed out (%s).", type(exc).__name__)
        raise RoutingUnavailableError("OSRM route request timed out.") from exc
    except httpx.HTTPStatusError as exc:
        logger.warning("OSRM returned HTTP status %s.", exc.response.status_code)
        raise RoutingUnavailableError(
            f"OSRM route service is unavailable (HTTP {exc.response.status_code})."
        ) from exc
    except httpx.RequestError as exc:
        logger.warning("OSRM request failed (%s)", type(exc).__name__)
        raise RoutingUnavailableError(
            f"OSRM route service is unavailable ({type(exc).__name__})."
        ) from exc

    try:
        payload = response.json()
        routes = payload["routes"]
        if not isinstance(routes, list) or not routes:
            raise ValueError("routes must be a non-empty list")
        route = routes[0]
        distance_m = route["distance"]
        if isinstance(distance_m, bool):
            raise ValueError("distance must be numeric")
        distance_km = _metres_to_km(float(distance_m))
        if not math.isfinite(distance_km) or distance_km < 0:
            raise ValueError("distance must be finite and non-negative")
        duration_s_raw = route["duration"]
        if isinstance(duration_s_raw, bool):
            raise ValueError("duration must be numeric")
        duration_seconds = float(duration_s_raw)
        if not math.isfinite(duration_seconds) or duration_seconds < 0:
            raise ValueError("duration must be finite and non-negative")
        legs = route["legs"]
        if not isinstance(legs, list) or len(legs) != 2:
            raise ValueError("legs must contain exactly two entries")
        origin_to_station_distance_km, origin_to_station_duration_seconds = _parse_leg(
            legs[0], "origin-to-station"
        )
        station_to_destination_distance_km, station_to_destination_duration_seconds = _parse_leg(
            legs[1], "station-to-destination"
        )
        waypoints = payload["waypoints"]
        if (
            not isinstance(waypoints, list)
            or len(waypoints) != 3
            or any(not isinstance(waypoint, dict) for waypoint in waypoints)
        ):
            raise ValueError("waypoints must contain three waypoint objects")
        origin_snapped_location, origin_snap_distance_m = _parse_waypoint(
            waypoints[0], "origin"
        )
        station_snapped_location, station_snap_distance_m = _parse_waypoint(
            waypoints[1], "station"
        )
        destination_snapped_location, destination_snap_distance_m = _parse_waypoint(
            waypoints[2], "destination"
        )
    except (ValueError, TypeError, KeyError, IndexError, OverflowError) as exc:
        raise RoutingMalformedResponseError(
            "OSRM returned a malformed route or waypoint response."
        ) from exc

    return RouteViaStopResult(
        distance_km=distance_km,
        duration_seconds=duration_seconds,
        origin_to_station_distance_km=origin_to_station_distance_km,
        origin_to_station_duration_seconds=origin_to_station_duration_seconds,
        station_to_destination_distance_km=station_to_destination_distance_km,
        station_to_destination_duration_seconds=station_to_destination_duration_seconds,
        origin_input_location=origin_coordinate,
        origin_snapped_location=origin_snapped_location,
        origin_snap_distance_m=origin_snap_distance_m,
        station_input_location=stop_coordinate,
        station_snapped_location=station_snapped_location,
        station_snap_distance_m=station_snap_distance_m,
        destination_input_location=destination_coordinate,
        destination_snapped_location=destination_snapped_location,
        destination_snap_distance_m=destination_snap_distance_m,
    )


def calculate_detour_distance(
    via_stop_distance_km: float,
    original_route_distance_km: float,
) -> float:
    """Return additional distance beyond the original route, in kilometres."""
    distances = (via_stop_distance_km, original_route_distance_km)
    for distance in distances:
        if isinstance(distance, bool) or not isinstance(distance, (int, float)):
            raise ValueError("route distances must be numeric")
        if isinstance(distance, float) and not math.isfinite(distance):
            raise ValueError("route distances must be finite")
        if distance < 0:
            raise ValueError("route distances must be non-negative")

    return via_stop_distance_km - original_route_distance_km


def calculate_detour_duration(
    via_stop_duration_seconds: float,
    original_route_duration_seconds: float,
) -> float:
    """Return additional travel duration beyond the original route, in seconds."""
    durations = (via_stop_duration_seconds, original_route_duration_seconds)
    for duration in durations:
        if isinstance(duration, bool) or not isinstance(duration, (int, float)):
            raise ValueError("route durations must be numeric")
        if isinstance(duration, float) and not math.isfinite(duration):
            raise ValueError("route durations must be finite")
        if duration < 0:
            raise ValueError("route durations must be non-negative")

    return via_stop_duration_seconds - original_route_duration_seconds
