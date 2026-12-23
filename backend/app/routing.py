"""OSRM driving route retrieval and demo-location resolution."""

import logging
import math
from dataclasses import dataclass

import httpx


logger = logging.getLogger(__name__)

OSRM_URL = "https://router.project-osrm.org/route/v1/driving"
OSRM_TABLE_URL = "https://router.project-osrm.org/table/v1/driving"
TIMEOUT_SECONDS = 10.0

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
        logger.warning("OSRM request failed (%s): %s", type(exc).__name__, exc)
        raise RoutingUnavailableError(
            f"OSRM route service is unavailable ({type(exc).__name__}): {exc}"
        ) from exc

    try:
        payload = response.json()
        route = payload["routes"][0]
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
        if not geometry.get("coordinates"):
            raise ValueError("empty route geometry")
    except (ValueError, TypeError, KeyError, IndexError, AttributeError) as exc:
        raise RoutingMalformedResponseError("OSRM returned a malformed route response.") from exc

    return {
        "distance_km": distance_m / 1000,
        "duration_minutes": duration_s / 60,
        "duration_seconds": duration_s,
        "geometry": geometry,
        # Retained for internal diagnostics. The API response model omits this
        # undeclared field, so the public endpoint response shape is unchanged.
        "waypoints": payload.get("waypoints"),
    }


def _validate_coordinate(name: str, coordinate: tuple[float, float]) -> tuple[float, float]:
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
        number /= 1000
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
        logger.warning("OSRM Table request failed (%s): %s", type(exc).__name__, exc)
        raise RoutingUnavailableError(
            f"OSRM Table service is unavailable ({type(exc).__name__}): {exc}"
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

    distance_km = float(distance_m) / 1000
    duration_seconds = float(duration_seconds)
    if not math.isfinite(distance_km) or not math.isfinite(duration_seconds):
        raise ValueError(f"{name} leg distance and duration must be finite")
    return distance_km, duration_seconds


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
        logger.warning("OSRM request failed (%s): %s", type(exc).__name__, exc)
        raise RoutingUnavailableError(
            f"OSRM route service is unavailable ({type(exc).__name__}): {exc}"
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
        distance_km = float(distance_m) / 1000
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
