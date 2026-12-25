"""Helpers for discovering places near a route."""

from dataclasses import dataclass
import logging
import math
import re
from time import perf_counter

import httpx


OVERPASS_URL = "https://overpass-api.de/api/interpreter"
OVERPASS_TIMEOUT_SECONDS = 20.0
logger = logging.getLogger(__name__)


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


_HISTORIC_ATTRACTION_FEATURES = {
    "archaeological_site", "battlefield", "castle", "city_gate", "fort",
    "manor", "memorial", "monument", "ruins", "tomb", "wayside_shrine",
}
_NATURAL_ATTRACTION_FEATURES = {
    "beach", "cave_entrance", "cliff", "glacier", "peak", "spring", "volcano",
}


def classify_osm_category(tags: dict[str, str]) -> str | None:
    """Return one supported category, using explicit attraction evidence.

    Specific existing amenity categories take precedence, followed by an
    explicit viewpoint, then feature-specific attractions, and finally a
    generic tourist attraction. Historic/natural features without visitor
    interest are deliberately not included.
    """
    amenity_categories = {
        "fuel": "fuel",
        "restaurant": "restaurant",
        "cafe": "cafe",
    }
    category = amenity_categories.get(tags.get("amenity"))
    if category is not None:
        return category

    tourism = tags.get("tourism")
    if tourism == "viewpoint":
        return "viewpoint"

    # tourism=attraction is explicit visitor-interest evidence. tourism=museum
    # is also an explicit visitor destination, but only historic-feature
    # combinations are assigned to the historical category.
    has_visitor_interest = tourism == "attraction"
    historic_feature = tags.get("historic") in _HISTORIC_ATTRACTION_FEATURES
    if historic_feature and (has_visitor_interest or tourism == "museum"):
        return "historical_attraction"

    natural_feature = (
        tags.get("natural") in _NATURAL_ATTRACTION_FEATURES
        or tags.get("waterway") == "waterfall"
    )
    if has_visitor_interest and natural_feature:
        return "natural_attraction"

    if has_visitor_interest:
        return "tourist_attraction"
    return None


def _overpass_timeout_error(exc: httpx.TimeoutException, started: float) -> OverpassUnavailableError:
    """Log timeout diagnostics without URLs, credentials or contact details."""
    message = str(exc).replace("\r", " ").replace("\n", " ")
    message = re.sub(r"(?i)\b(?:https?|socks[45]h?)://[^\s'\"<>]+", "[redacted URL]", message)
    message = re.sub(
        r"(?i)\b(?:proxy-authorization|authorization|set-cookie|cookie)\s*[:=].*",
        "[redacted header]",
        message,
    )
    message = re.sub(r"(?i)\bbearer\s+[^\s,;]+", "Bearer [redacted]", message)
    message = re.sub(
        r"(?i)\b(?:authorization|password|passwd|token|api[_-]?key|secret)\s*[:=]\s*[^\s,;]+",
        "[redacted credential]",
        message,
    )
    message = re.sub(r"\b[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}\b", "[redacted email]", message)
    logger.warning(
        "Overpass timeout type=%s endpoint=%s duration_seconds=%.3f timeout_seconds=%.1f message=%s",
        type(exc).__name__, OVERPASS_URL, perf_counter() - started, OVERPASS_TIMEOUT_SECONDS, message,
    )
    return OverpassUnavailableError("Overpass request timed out.")


async def fetch_overpass(query: str) -> dict:
    """POST an Overpass query and return its JSON object response."""
    started = perf_counter()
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
    except httpx.ConnectTimeout as exc:
        raise _overpass_timeout_error(exc, started) from exc
    except httpx.ReadTimeout as exc:
        raise _overpass_timeout_error(exc, started) from exc
    except httpx.WriteTimeout as exc:
        raise _overpass_timeout_error(exc, started) from exc
    except httpx.PoolTimeout as exc:
        raise _overpass_timeout_error(exc, started) from exc
    except httpx.TimeoutException as exc:
        raise _overpass_timeout_error(exc, started) from exc
    except httpx.HTTPStatusError as exc:
        from datetime import timezone
        from email.utils import format_datetime, parsedate_to_datetime

        status = exc.response.status_code
        if status == 429:
            classification = "rate_limited"
        elif status == 502:
            classification = "bad_gateway"
        elif status == 503:
            classification = "service_unavailable"
        elif 400 <= status < 500:
            classification = "client_error"
        elif 500 <= status < 600:
            classification = "server_error"
        else:
            classification = "unexpected_status"

        retry_after = None
        value = exc.response.headers.get("Retry-After", "").strip()
        if value and len(value) <= 128:
            if value.isascii() and value.isdigit() and len(value) <= 9:
                retry_after = str(int(value))
            else:
                try:
                    date = parsedate_to_datetime(value)
                    if date.tzinfo is not None:
                        retry_after = format_datetime(date.astimezone(timezone.utc), usegmt=True)
                except (TypeError, ValueError, OverflowError):
                    pass

        logger.warning(
            "Overpass HTTP failure status=%d duration_seconds=%.3f classification=%s retry_after=%s",
            status, perf_counter() - started, classification, retry_after,
        )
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
        raise OverpassMalformedResponseError("Overpass response must be a dictionary")
    if "elements" not in data:
        raise OverpassMalformedResponseError("Overpass response must contain an 'elements' key")

    elements = data["elements"]
    if not isinstance(elements, list):
        raise OverpassMalformedResponseError("Overpass response 'elements' must be a list")
    if any(not isinstance(element, dict) for element in elements):
        raise OverpassMalformedResponseError("Every Overpass element must be a dictionary")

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

    category = classify_osm_category(tags)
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
    """Fetch route-segment boxes sequentially, returning unique places on success."""
    # geo also uses OSMPlace, so import the geometry helper after module loading.
    from app.geo import route_segment_bboxes

    started = perf_counter()
    unique: dict[str, OSMPlace] = {}
    completed = False
    try:
        boxes = route_segment_bboxes(geometry)
        logger.info("overpass discovery route_segments=%d", len(boxes))
        for index, bbox in enumerate(boxes, start=1):
            south, west, north, east = bbox
            query = build_overpass_query(bbox)
            segment_started = perf_counter()
            request_duration = None
            element_count = None
            try:
                try:
                    response = await fetch_overpass(query)
                finally:
                    request_duration = perf_counter() - segment_started
                parsed = parse_overpass_response(response)
                element_count = len(response["elements"])
                for place in parsed:
                    unique.setdefault(place.stop_id, place)
            finally:
                logger.info(
                    "overpass segment=%d total_segments=%d width_degrees=%.6f "
                    "height_degrees=%.6f duration_seconds=%.6f elements_returned=%s",
                    index, len(boxes), east - west, north - south,
                    request_duration, element_count,
                )
        completed = True
        return list(unique.values())
    finally:
        logger.info(
            "overpass discovery duration_seconds=%.6f unique_places=%d completed=%s",
            perf_counter() - started, len(unique), completed,
        )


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
        f'  nwr["amenity"~"^(restaurant|cafe)$"]({bounds});\n'
        f'  nwr["tourism"="viewpoint"]({bounds});\n'
        f'  nwr["tourism"="attraction"]({bounds});\n'
        f'  nwr["tourism"="museum"]["historic"]({bounds});\n'
        ");\n"
        "out center tags;"
    )
