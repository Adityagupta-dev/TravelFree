"""Helpers for discovering places near a route."""

from dataclasses import dataclass
import math

import httpx


OVERPASS_URL = "https://overpass-api.de/api/interpreter"
OVERPASS_TIMEOUT_SECONDS = 20.0


class OverpassError(Exception):
    """Base class for Overpass provider failures."""


class OverpassUnavailableError(OverpassError):
    """The Overpass service could not complete the request."""


class OverpassMalformedResponseError(OverpassError):
    """The Overpass response was not valid JSON object data."""


@dataclass(frozen=True)
class OSMPlace:
    stop_id: str
    osm_type: str
    osm_id: int
    name: str | None
    category: str
    latitude: float
    longitude: float
    tags: dict[str, str]


async def fetch_overpass(query: str) -> dict:
    """POST an Overpass query and return its JSON object response."""
    try:
        async with httpx.AsyncClient(
            timeout=OVERPASS_TIMEOUT_SECONDS,
            headers={
                "User-Agent": "TravelFree/0.1 (contact: gaditya.dev03@gmail.com)",
                "Accept": "application/json",
            },
        ) as client:
            response = await client.post(OVERPASS_URL, content=query)
            response.raise_for_status()
    except httpx.TimeoutException as exc:
        raise OverpassUnavailableError("Overpass request timed out.") from exc
    except httpx.HTTPStatusError as exc:
        raise OverpassUnavailableError(
            f"Overpass returned HTTP status {exc.response.status_code}."
        ) from exc
    except httpx.RequestError as exc:
        raise OverpassUnavailableError("Overpass request failed.") from exc

    try:
        payload = response.json()
    except ValueError as exc:
        raise OverpassMalformedResponseError(
            "Overpass returned invalid JSON."
        ) from exc

    if not isinstance(payload, dict):
        raise OverpassMalformedResponseError(
            "Overpass JSON response must be an object."
        )
    return payload


def get_overpass_elements(data: dict) -> list[dict]:
    """Validate an Overpass response and return its element dictionaries."""
    if not isinstance(data, dict):
        raise ValueError("Overpass response must be a dictionary")
    if "elements" not in data:
        raise ValueError("Overpass response must contain an 'elements' key")

    elements = data["elements"]
    if not isinstance(elements, list):
        raise ValueError("Overpass response 'elements' must be a list")
    if any(not isinstance(element, dict) for element in elements):
        raise ValueError("Every Overpass element must be a dictionary")

    return elements


def parse_osm_element(element: dict) -> OSMPlace | None:
    """Normalize one supported Overpass element, or skip it when invalid."""
    if not isinstance(element, dict):
        return None

    osm_type = element.get("type")
    if not isinstance(osm_type, str):
        return None
    if osm_type not in {"node", "way", "relation"}:
        return None

    osm_id = element.get("id")
    if isinstance(osm_id, bool) or not isinstance(osm_id, int) or osm_id <= 0:
        return None

    tags = element.get("tags", {})
    if not isinstance(tags, dict):
        return None
    if any(not isinstance(key, str) or not isinstance(value, str) for key, value in tags.items()):
        return None

    category_by_amenity = {
        "fuel": "fuel",
        "restaurant": "restaurant",
        "cafe": "cafe",
    }
    category = category_by_amenity.get(tags.get("amenity"))
    if category is None and tags.get("tourism") == "viewpoint":
        category = "viewpoint"
    if category is None:
        return None

    if osm_type == "node":
        latitude = element.get("lat")
        longitude = element.get("lon")
    else:
        center = element.get("center")
        if not isinstance(center, dict):
            return None
        latitude = center.get("lat")
        longitude = center.get("lon")

    for coordinate in (latitude, longitude):
        if (
            isinstance(coordinate, bool)
            or not isinstance(coordinate, (int, float))
        ):
            return None

    if not -90 <= latitude <= 90 or not -180 <= longitude <= 180:
        return None

    return OSMPlace(
        stop_id=f"{osm_type}/{osm_id}",
        osm_type=osm_type,
        osm_id=osm_id,
        name=tags.get("name"),
        category=category,
        latitude=latitude,
        longitude=longitude,
        tags=tags,
    )


def parse_overpass_response(data: dict) -> list[OSMPlace]:
    """Parse all supported place elements from one Overpass response."""
    elements = get_overpass_elements(data)
    places = []

    for element in elements:
        place = parse_osm_element(element)
        if place is not None:
            places.append(place)

    return places


async def discover_places(geometry: dict) -> list[OSMPlace]:
    """Fetch and parse OSM candidates within a route's bounding box."""
    bbox = route_bbox(geometry)
    query = build_overpass_query(bbox)
    response = await fetch_overpass(query)
    return parse_overpass_response(response)


def route_bbox(
    geometry: dict,
    padding_degrees: float = 0.1,
) -> tuple[float, float, float, float]:
    """Return an Overpass bbox as (south, west, north, east).

    Coordinates in GeoJSON are longitude, latitude. Padding is expressed in
    degrees and expands each side of the route's bounding box.
    """
    if not isinstance(geometry, dict) or geometry.get("type") != "LineString":
        raise ValueError("geometry must be a GeoJSON LineString")

    if "coordinates" not in geometry:
        raise ValueError("LineString geometry must include coordinates")

    coordinates = geometry["coordinates"]
    if not isinstance(coordinates, list):
        raise ValueError("LineString coordinates must be a list")
    if len(coordinates) < 2:
        raise ValueError("LineString must contain at least two coordinate pairs")

    if (
        isinstance(padding_degrees, bool)
        or not isinstance(padding_degrees, (int, float))
        or not math.isfinite(padding_degrees)
        or padding_degrees < 0
    ):
        raise ValueError("padding_degrees must be a finite, non-negative number")

    longitudes = []
    latitudes = []

    for coordinate in coordinates:
        if not isinstance(coordinate, (list, tuple)) or len(coordinate) < 2:
            raise ValueError("each coordinate must contain longitude and latitude")

        longitude, latitude = coordinate[0], coordinate[1]
        for value, label in ((longitude, "longitude"), (latitude, "latitude")):
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
            ):
                raise ValueError(f"{label} must be a finite number")

        if not -180 <= longitude <= 180:
            raise ValueError("longitude must be between -180 and 180")
        if not -90 <= latitude <= 90:
            raise ValueError("latitude must be between -90 and 90")

        longitudes.append(longitude)
        latitudes.append(latitude)

    south = min(latitudes) - padding_degrees
    west = min(longitudes) - padding_degrees
    north = max(latitudes) + padding_degrees
    east = max(longitudes) + padding_degrees

    if south < -90 or north > 90:
        raise ValueError("padding would move latitude bounds outside -90 to 90")
    if west < -180 or east > 180:
        raise ValueError("padding would move longitude bounds outside -180 to 180")

    return (south, west, north, east)


def build_overpass_query(
    bbox: tuple[float, float, float, float],
) -> str:
    """Build an Overpass QL query for places within (south, west, north, east)."""
    if not isinstance(bbox, (tuple, list)) or len(bbox) != 4:
        raise ValueError("bbox must contain south, west, north, and east")

    south, west, north, east = bbox
    for value, label in (
        (south, "south"),
        (west, "west"),
        (north, "north"),
        (east, "east"),
    ):
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
        ):
            raise ValueError(f"bbox {label} must be a finite number")

    if not -90 <= south <= 90 or not -90 <= north <= 90:
        raise ValueError("bbox latitude bounds must be between -90 and 90")
    if not -180 <= west <= 180 or not -180 <= east <= 180:
        raise ValueError("bbox longitude bounds must be between -180 and 180")
    if south > north:
        raise ValueError("bbox south must not be greater than north")
    if west > east:
        raise ValueError("bbox west must not be greater than east")

    bounds = f"{south},{west},{north},{east}"
    return (
        "[out:json][timeout:25];\n"
        "(\n"
        f'  nwr["amenity"="fuel"]({bounds});\n'
        f'  nwr["amenity"~"restaurant|cafe"]({bounds});\n'
        f'  nwr["tourism"="viewpoint"]({bounds});\n'
        ");\n"
        "out center tags;"
    )
