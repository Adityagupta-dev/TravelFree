import logging
import math
import re

import httpx
import pytest

from app.places import (
    OSMPlace,
    OverpassMalformedResponseError,
    OverpassUnavailableError,
    build_overpass_query,
    classify_osm_category,
    discover_places,
    fetch_overpass,
    get_overpass_elements,
    parse_overpass_response,
    parse_osm_element,
    route_bbox,
)


def test_route_bbox_returns_overpass_order_for_valid_line_string():
    geometry = {
        "type": "LineString",
        "coordinates": [[72.8, 19.1], [73.2, 18.7], [73.0, 18.9]],
    }

    assert route_bbox(geometry, padding_degrees=0) == (18.7, 72.8, 19.1, 73.2)


def test_route_bbox_expands_bounds_by_padding():
    geometry = {"type": "LineString", "coordinates": [[72.8, 19.1], [73.2, 18.7]]}

    assert route_bbox(geometry, padding_degrees=0.1) == pytest.approx(
        (18.6, 72.7, 19.2, 73.3)
    )


@pytest.mark.parametrize("geometry", [None, [], "LineString", {"type": "Point"}])
def test_route_bbox_rejects_wrong_geometry_type(geometry):
    with pytest.raises(ValueError, match="GeoJSON LineString"):
        route_bbox(geometry)


def test_route_bbox_rejects_missing_coordinates():
    with pytest.raises(ValueError, match="include coordinates"):
        route_bbox({"type": "LineString"})


@pytest.mark.parametrize("coordinates", [None, "not a list", (), []])
def test_route_bbox_rejects_non_list_or_empty_coordinates(coordinates):
    with pytest.raises(ValueError, match="coordinate"):
        route_bbox({"type": "LineString", "coordinates": coordinates})


def test_route_bbox_rejects_only_one_coordinate_pair():
    with pytest.raises(ValueError, match="at least two"):
        route_bbox({"type": "LineString", "coordinates": [[72.8, 19.1]]})


@pytest.mark.parametrize("coordinate", [None, "72.8,19.1", [], [72.8]])
def test_route_bbox_rejects_malformed_coordinate_pairs(coordinate):
    geometry = {"type": "LineString", "coordinates": [coordinate, [73.0, 19.0]]}

    with pytest.raises(ValueError, match="coordinate"):
        route_bbox(geometry)


def test_route_bbox_uses_longitude_and_latitude_from_three_value_coordinate():
    geometry = {"type": "LineString", "coordinates": [[72.8, 19.1, 4], [73.0, 19.0, 5]]}

    assert route_bbox(geometry, padding_degrees=0) == (19.0, 72.8, 19.1, 73.0)


@pytest.mark.parametrize("value", ["72.8", True, False, math.nan, math.inf, -math.inf])
def test_route_bbox_rejects_invalid_longitude_values(value):
    geometry = {"type": "LineString", "coordinates": [[value, 19.0], [73.0, 19.1]]}

    with pytest.raises(ValueError, match="longitude"):
        route_bbox(geometry)


@pytest.mark.parametrize("value", ["19.0", True, False, math.nan, math.inf, -math.inf])
def test_route_bbox_rejects_invalid_latitude_values(value):
    geometry = {"type": "LineString", "coordinates": [[72.8, value], [73.0, 19.1]]}

    with pytest.raises(ValueError, match="latitude"):
        route_bbox(geometry)


@pytest.mark.parametrize("longitude", [-180.1, 180.1])
def test_route_bbox_rejects_out_of_range_longitude(longitude):
    geometry = {
        "type": "LineString",
        "coordinates": [[longitude, 19.0], [longitude, 19.1]],
    }

    with pytest.raises(ValueError, match="longitude must be between"):
        route_bbox(geometry, padding_degrees=0)


@pytest.mark.parametrize("latitude", [-90.1, 90.1])
def test_route_bbox_rejects_out_of_range_latitude(latitude):
    geometry = {
        "type": "LineString",
        "coordinates": [[72.8, latitude], [73.0, latitude]],
    }

    with pytest.raises(ValueError, match="latitude must be between"):
        route_bbox(geometry, padding_degrees=0)


@pytest.mark.parametrize("padding", ["0.1", True, False, math.nan, math.inf, -math.inf, -0.01])
def test_route_bbox_rejects_invalid_padding(padding):
    geometry = {"type": "LineString", "coordinates": [[72.8, 19.0], [73.0, 19.1]]}

    with pytest.raises(ValueError, match="padding_degrees"):
        route_bbox(geometry, padding_degrees=padding)


@pytest.mark.parametrize(
    ("coordinates", "padding"),
    [([[-180, 0], [-179, 1]], 1), ([[179, 0], [180, 1]], 1)],
)
def test_route_bbox_rejects_padding_beyond_longitude_limits(coordinates, padding):
    with pytest.raises(ValueError, match="longitude bounds"):
        route_bbox({"type": "LineString", "coordinates": coordinates}, padding)


@pytest.mark.parametrize(
    ("coordinates", "padding"),
    [([[0, -90], [1, -89]], 1), ([[0, 89], [1, 90]], 1)],
)
def test_route_bbox_rejects_padding_beyond_latitude_limits(coordinates, padding):
    with pytest.raises(ValueError, match="latitude bounds"):
        route_bbox({"type": "LineString", "coordinates": coordinates}, padding)


def test_build_overpass_query_includes_expected_categories_and_bbox_order():
    query = build_overpass_query((18.6, 72.7, 19.2, 73.3))

    assert "[out:json][timeout:25];" in query
    assert 'nwr["amenity"="fuel"](18.6,72.7,19.2,73.3);' in query
    assert 'nwr["amenity"~"^(restaurant|cafe)$"](18.6,72.7,19.2,73.3);' in query
    assert 'nwr["tourism"="viewpoint"](18.6,72.7,19.2,73.3);' in query
    assert 'nwr["tourism"="attraction"](18.6,72.7,19.2,73.3);' in query
    assert 'nwr["tourism"="museum"]["historic"](18.6,72.7,19.2,73.3);' in query
    assert 'nwr["waterway"="waterfall"]' not in query
    assert 'nwr["historic"]' not in query
    assert 'nwr["natural"]' not in query
    assert query.endswith("out center tags;")


@pytest.mark.parametrize(
    "bbox",
    [
        None,
        "18.6,72.7,19.2,73.3",
        (18.6, 72.7, 19.2),
        (18.6, 72.7, 19.2, 73.3, 74.0),
    ],
)
def test_build_overpass_query_rejects_invalid_bbox_structure(bbox):
    with pytest.raises(ValueError, match="bbox"):
        build_overpass_query(bbox)


@pytest.mark.parametrize("invalid_value", ["18.6", True, math.nan, math.inf, -math.inf])
def test_build_overpass_query_rejects_non_finite_or_non_numeric_values(invalid_value):
    with pytest.raises(ValueError, match="finite number"):
        build_overpass_query((invalid_value, 72.7, 19.2, 73.3))


@pytest.mark.parametrize(
    "bbox",
    [
        (-90.1, 72.7, 19.2, 73.3),
        (18.6, 72.7, 90.1, 73.3),
        (18.6, -180.1, 19.2, 73.3),
        (18.6, 72.7, 19.2, 180.1),
        (19.2, 72.7, 18.6, 73.3),
        (18.6, 73.3, 19.2, 72.7),
    ],
)
def test_build_overpass_query_rejects_out_of_range_or_reversed_bounds(bbox):
    with pytest.raises(ValueError, match="bbox"):
        build_overpass_query(bbox)


def test_get_overpass_elements_returns_valid_element_list():
    elements = [{"type": "node", "id": 123, "tags": {"amenity": "fuel"}}]

    assert get_overpass_elements({"elements": elements}) == elements


def test_get_overpass_elements_accepts_empty_list():
    assert get_overpass_elements({"elements": []}) == []


@pytest.mark.parametrize("data", [None, [], "response", 42])
def test_get_overpass_elements_rejects_non_dictionary_response(data):
    with pytest.raises(OverpassMalformedResponseError, match="response must be a dictionary"):
        get_overpass_elements(data)


def test_get_overpass_elements_rejects_missing_elements_key():
    with pytest.raises(OverpassMalformedResponseError, match="elements.*key"):
        get_overpass_elements({"version": 0.6})


@pytest.mark.parametrize("elements", [None, {}, "not a list", 1])
def test_get_overpass_elements_rejects_non_list_elements(elements):
    with pytest.raises(OverpassMalformedResponseError, match="elements.*list"):
        get_overpass_elements({"elements": elements})


@pytest.mark.parametrize("elements", [[None], [1], ["element"], [{}, "invalid"]])
def test_get_overpass_elements_rejects_non_dictionary_element(elements):
    with pytest.raises(OverpassMalformedResponseError, match="Every Overpass element"):
        get_overpass_elements({"elements": elements})


@pytest.mark.parametrize(
    ("element", "expected_type", "expected_id", "expected_category", "latitude", "longitude"),
    [
        (
            {"type": "node", "id": 123, "lat": 19.1, "lon": 72.8,
             "tags": {"amenity": "fuel", "name": "Station"}},
            "node", 123, "fuel", 19.1, 72.8,
        ),
        (
            {"type": "way", "id": 456, "center": {"lat": 19.2, "lon": 72.9},
             "tags": {"amenity": "restaurant", "name": "Eatery"}},
            "way", 456, "restaurant", 19.2, 72.9,
        ),
        (
            {"type": "relation", "id": 789, "center": {"lat": 19.3, "lon": 73.0},
             "tags": {"tourism": "viewpoint", "name": "Lookout"}},
            "relation", 789, "viewpoint", 19.3, 73.0,
        ),
    ],
)
def test_parse_osm_element_normalizes_supported_osm_types(
    element, expected_type, expected_id, expected_category, latitude, longitude
):
    place = parse_osm_element(element)

    assert place == OSMPlace(
        stop_id=f"{expected_type}/{expected_id}",
        osm_type=expected_type,
        osm_id=expected_id,
        name=element["tags"]["name"],
        category=expected_category,
        latitude=latitude,
        longitude=longitude,
        tags=element["tags"],
    )


@pytest.mark.parametrize(
    ("amenity", "category"),
    [("fuel", "fuel"), ("restaurant", "restaurant"), ("cafe", "cafe")],
)
def test_parse_osm_element_maps_supported_amenities(amenity, category):
    place = parse_osm_element({
        "type": "node", "id": 12, "lat": 19.0, "lon": 73.0,
        "tags": {"amenity": amenity},
    })

    assert place is not None
    assert place.category == category
    assert place.name is None


@pytest.mark.parametrize(
    ("tags", "category"),
    [
        ({"tourism": "attraction", "historic": "castle"}, "historical_attraction"),
        ({"tourism": "museum", "historic": "archaeological_site"}, "historical_attraction"),
        ({"tourism": "attraction", "natural": "peak"}, "natural_attraction"),
        ({"tourism": "attraction", "waterway": "waterfall"}, "natural_attraction"),
        ({"tourism": "attraction", "name": "Visitor site"}, "tourist_attraction"),
    ],
)
def test_classify_osm_category_maps_explicit_new_attractions(tags, category):
    assert classify_osm_category(tags) == category
    place = parse_osm_element({"type": "node", "id": 18, "lat": 19, "lon": 73, "tags": tags})
    assert place is not None
    assert place.category == category
    assert place.tags == tags


@pytest.mark.parametrize(
    ("tags", "category"),
    [
        ({"amenity": "fuel", "tourism": "attraction", "historic": "castle"}, "fuel"),
        ({"amenity": "restaurant", "tourism": "viewpoint"}, "restaurant"),
        ({"amenity": "cafe", "tourism": "viewpoint"}, "cafe"),
        ({"tourism": "viewpoint", "historic": "castle", "natural": "peak"}, "viewpoint"),
        ({"tourism": "attraction", "historic": "castle", "natural": "peak"}, "historical_attraction"),
        ({"tourism": "attraction", "natural": "peak", "waterway": "waterfall"}, "natural_attraction"),
    ],
)
def test_classification_precedence_returns_exactly_one_category(tags, category):
    assert classify_osm_category(tags) == category
    place = parse_osm_element({"type": "node", "id": 19, "lat": 19, "lon": 73, "tags": tags})
    assert place is not None
    assert place.category == category


@pytest.mark.parametrize(
    "tags",
    [
        {"historic": "castle"},
        {"historic": "monument"},
        {"natural": "peak"},
        {"natural": "cave_entrance"},
        {"waterway": "waterfall"},
    ],
)
def test_historic_and_natural_features_without_visitor_interest_are_excluded(tags):
    assert classify_osm_category(tags) is None


def test_overlapping_attraction_tags_create_one_classification_and_keep_all_tags():
    tags = {
        "tourism": "attraction",
        "historic": "castle",
        "natural": "peak",
        "name": "Historic Peak Fort",
        "access": "yes",
    }
    data = {"elements": [{"type": "node", "id": 20, "lat": 19, "lon": 73, "tags": tags}]}

    places = parse_overpass_response(data)

    assert len(places) == 1
    assert places[0].category == "historical_attraction"
    assert places[0].tags == tags


def test_parse_osm_element_preserves_missing_name_as_none():
    place = parse_osm_element({
        "type": "node", "id": 13, "lat": 19.0, "lon": 73.0,
        "tags": {"amenity": "cafe"},
    })

    assert place is not None
    assert place.name is None


@pytest.mark.parametrize(
    "element",
    [
        {"type": "node", "id": 1, "lat": 19, "lon": 73, "tags": {"amenity": "bar"}},
        {"type": "node", "id": 1, "lat": 19, "lon": 73, "tags": {"shop": "fuel"}},
    ],
)
def test_parse_osm_element_skips_unsupported_categories(element):
    assert parse_osm_element(element) is None


@pytest.mark.parametrize(
    "element",
    [
        None,
        [],
        {"type": "area", "id": 1, "lat": 19, "lon": 73, "tags": {"amenity": "fuel"}},
        {"type": [], "id": 1, "lat": 19, "lon": 73, "tags": {"amenity": "fuel"}},
        {"type": {}, "id": 1, "lat": 19, "lon": 73, "tags": {"amenity": "fuel"}},
        {"type": "node", "id": True, "lat": 19, "lon": 73, "tags": {"amenity": "fuel"}},
        {"type": "node", "id": 0, "lat": 19, "lon": 73, "tags": {"amenity": "fuel"}},
        {"type": "node", "id": -1, "lat": 19, "lon": 73, "tags": {"amenity": "fuel"}},
        {"type": "node", "id": 1.2, "lat": 19, "lon": 73, "tags": {"amenity": "fuel"}},
        {"type": "node", "id": 1, "lat": 19, "lon": 73, "tags": None},
        {"type": "node", "id": 1, "lat": 19, "lon": 73, "tags": {"amenity": 5}},
        {"type": "node", "id": 1, "lat": 19, "lon": 73, "tags": {5: "fuel"}},
        {"type": "node", "id": 1, "lon": 73, "tags": {"amenity": "fuel"}},
        {"type": "way", "id": 1, "lat": 19, "lon": 73, "tags": {"amenity": "fuel"}},
        {"type": "node", "id": 1, "lat": True, "lon": 73, "tags": {"amenity": "fuel"}},
        {"type": "node", "id": 1, "lat": math.nan, "lon": 73, "tags": {"amenity": "fuel"}},
        {"type": "node", "id": 1, "lat": math.inf, "lon": 73, "tags": {"amenity": "fuel"}},
        {"type": "node", "id": 1, "lat": -math.inf, "lon": 73, "tags": {"amenity": "fuel"}},
        {"type": "node", "id": 1, "lat": 10**1000, "lon": 73, "tags": {"amenity": "fuel"}},
        {"type": "node", "id": 1, "lat": 19, "lon": 10**1000, "tags": {"amenity": "fuel"}},
        {"type": "node", "id": 1, "lat": 91, "lon": 73, "tags": {"amenity": "fuel"}},
        {"type": "node", "id": 1, "lat": 19, "lon": 181, "tags": {"amenity": "fuel"}},
    ],
)
def test_parse_osm_element_returns_none_for_malformed_records(element):
    assert parse_osm_element(element) is None


def test_parse_overpass_response_returns_all_valid_elements_in_order():
    data = {
        "elements": [
            {"type": "node", "id": 21, "lat": 19.1, "lon": 72.8,
             "tags": {"amenity": "fuel", "name": "Pump"}},
            {"type": "way", "id": 22, "center": {"lat": 19.2, "lon": 72.9},
             "tags": {"amenity": "cafe", "name": "Cafe"}},
            {"type": "relation", "id": 23, "center": {"lat": 19.3, "lon": 73.0},
             "tags": {"tourism": "viewpoint", "name": "Viewpoint"}},
        ]
    }

    places = parse_overpass_response(data)

    assert [place.stop_id for place in places] == ["node/21", "way/22", "relation/23"]


def test_parse_overpass_response_keeps_valid_records_and_skips_invalid_ones():
    data = {
        "elements": [
            {"type": "node", "id": 31, "lat": 19.1, "lon": 72.8,
             "tags": {"amenity": "fuel"}},
            {"type": "node", "id": 32, "lat": 19.2, "lon": 72.9,
             "tags": {"amenity": "unsupported"}},
            {"type": "way", "id": 33, "tags": {"amenity": "cafe"}},
            {"type": "node", "id": 34, "lat": 19.3, "lon": 73.0,
             "tags": {"amenity": "restaurant"}},
        ]
    }

    places = parse_overpass_response(data)

    assert [place.stop_id for place in places] == ["node/31", "node/34"]


def test_parse_overpass_response_skips_unsupported_categories():
    data = {"elements": [
        {"type": "node", "id": 41, "lat": 19.1, "lon": 72.8,
         "tags": {"amenity": "bar"}},
    ]}

    assert parse_overpass_response(data) == []


def test_parse_overpass_response_accepts_empty_elements():
    assert parse_overpass_response({"elements": []}) == []


@pytest.mark.parametrize("data", [None, [], {}, {"elements": None}, {"elements": [None]}])
def test_parse_overpass_response_rejects_invalid_outer_structure(data):
    with pytest.raises(OverpassMalformedResponseError):
        parse_overpass_response(data)


class MockOverpassResponse:
    def __init__(self, payload=None, error=None):
        self.payload = payload
        self.error = error

    def raise_for_status(self):
        if self.error is not None:
            raise self.error

    def json(self):
        if isinstance(self.payload, Exception):
            raise self.payload
        return self.payload


class MockOverpassClient:
    def __init__(self, response=None, error=None, **kwargs):
        self.response = response
        self.error = error
        self.kwargs = kwargs
        self.request = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def post(self, url, content):
        self.request = (url, content)
        if self.error is not None:
            raise self.error
        return self.response


@pytest.mark.asyncio
async def test_fetch_overpass_posts_query_and_returns_json(monkeypatch):
    payload = {"elements": [{"type": "node", "id": 1}]}
    client = None

    def mock_client(**kwargs):
        nonlocal client
        client = MockOverpassClient(
            response=MockOverpassResponse(payload=payload), **kwargs
        )
        return client

    monkeypatch.setattr("app.places.httpx.AsyncClient", mock_client)

    result = await fetch_overpass("[out:json];out; ")

    assert result == payload
    assert client.request == ("https://overpass-api.de/api/interpreter", "[out:json];out; ")
    assert client.kwargs == {
        "timeout": 20.0,
        "headers": {
            "User-Agent": "TravelFree/0.1 (contact: gaditya.dev03@gmail.com)",
            "Accept": "application/json",
        },
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [429, 502])
async def test_fetch_overpass_maps_http_status_error(monkeypatch, status):
    request = httpx.Request("POST", "https://overpass-api.de/api/interpreter")
    response = httpx.Response(status, request=request)
    error = httpx.HTTPStatusError("Provider error", request=request, response=response)
    client = MockOverpassClient(response=MockOverpassResponse(error=error))
    monkeypatch.setattr("app.places.httpx.AsyncClient", lambda **kwargs: client)

    with pytest.raises(OverpassUnavailableError, match=f"HTTP status {status}"):
        await fetch_overpass("query")


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "classification"), [
    (429, "rate_limited"),
    (502, "bad_gateway"),
    (503, "service_unavailable"),
    (404, "client_error"),
    (500, "server_error"),
    (302, "unexpected_status"),
])
@pytest.mark.parametrize(("retry_header", "expected_retry"), [
    ("120", "120"),
    ("Wed, 21 Oct 2015 07:28:00 GMT", "Wed, 21 Oct 2015 07:28:00 GMT"),
    ("secret-token-value", "None"),
    ("9" * 200, "None"),
    (None, "None"),
])
async def test_fetch_overpass_logs_safe_status_diagnostics(
    monkeypatch, caplog, status, classification, retry_header, expected_retry
):
    request = httpx.Request("POST", "https://overpass-api.de/api/interpreter")
    headers = {} if retry_header is None else {"Retry-After": retry_header}
    response = httpx.Response(
        status, request=request, headers=headers, text="private upstream body"
    )
    error = httpx.HTTPStatusError("private upstream body", request=request, response=response)
    client = MockOverpassClient(response=MockOverpassResponse(error=error))
    monkeypatch.setattr("app.places.httpx.AsyncClient", lambda **kwargs: client)

    logger = logging.getLogger("app.places")
    monkeypatch.setattr(logger, "propagate", False)
    logger.addHandler(caplog.handler)
    try:
        with caplog.at_level(logging.WARNING, logger="app.places"):
            with pytest.raises(OverpassUnavailableError, match=f"HTTP status {status}") as caught:
                await fetch_overpass("private query")
    finally:
        logger.removeHandler(caplog.handler)

    assert caught.value.__cause__ is error
    message = next(record.getMessage() for record in caplog.records if record.name == "app.places")
    assert f"status={status}" in message
    assert "duration_seconds=" in message
    assert f"classification={classification}" in message
    assert f"retry_after={expected_retry}" in message
    for sensitive in ("private upstream body", "private query", "secret-token-value"):
        assert sensitive not in message


@pytest.mark.asyncio
@pytest.mark.parametrize("timeout_type", [
    httpx.ConnectTimeout,
    httpx.ReadTimeout,
    httpx.WriteTimeout,
    httpx.PoolTimeout,
    httpx.TimeoutException,
])
async def test_fetch_overpass_logs_and_chains_timeout(monkeypatch, caplog, timeout_type):
    error = timeout_type(
        "late https://user:password@example.com/path token=secret-value contact=person@example.com "
        "Authorization: Basic encoded-credential"
    )
    client = MockOverpassClient(error=error)
    monkeypatch.setattr("app.places.httpx.AsyncClient", lambda **kwargs: client)

    logger = logging.getLogger("app.places")
    monkeypatch.setattr(logger, "propagate", False)
    logger.addHandler(caplog.handler)
    try:
        with caplog.at_level(logging.WARNING, logger="app.places"):
            with pytest.raises(OverpassUnavailableError, match="timed out") as caught:
                await fetch_overpass("private query")
    finally:
        logger.removeHandler(caplog.handler)

    assert caught.value.__cause__ is error
    message = next(record.getMessage() for record in caplog.records if record.name == "app.places")
    assert f"type={timeout_type.__name__}" in message
    assert "endpoint=https://overpass-api.de/api/interpreter" in message
    assert "duration_seconds=" in message
    assert "timeout_seconds=20.0" in message
    assert "message=late" in message
    for sensitive in (
        "user:password", "example.com", "secret-value", "person@", "private query", "encoded-credential",
    ):
        assert sensitive not in message


@pytest.mark.asyncio
async def test_fetch_overpass_maps_other_request_error(monkeypatch):
    client = MockOverpassClient(error=httpx.ConnectError("offline"))
    monkeypatch.setattr("app.places.httpx.AsyncClient", lambda **kwargs: client)

    with pytest.raises(OverpassUnavailableError, match="request failed"):
        await fetch_overpass("query")


@pytest.mark.asyncio
async def test_fetch_overpass_maps_invalid_json(monkeypatch):
    client = MockOverpassClient(response=MockOverpassResponse(payload=ValueError("bad JSON")))
    monkeypatch.setattr("app.places.httpx.AsyncClient", lambda **kwargs: client)

    with pytest.raises(OverpassMalformedResponseError, match="invalid JSON"):
        await fetch_overpass("query")


@pytest.mark.asyncio
async def test_discover_places_composes_helpers_and_returns_places(monkeypatch):
    geometry = {"type": "LineString", "coordinates": [[72.8, 19.0], [73.0, 19.2]]}
    expected_places = [OSMPlace(
        stop_id="node/51", osm_type="node", osm_id=51, name="Pump",
        category="fuel", latitude=19.1, longitude=72.9,
        tags={"amenity": "fuel", "name": "Pump"},
    )]
    observed = {}

    def fake_route_segment_bboxes(received_geometry):
        observed["geometry"] = received_geometry
        return [(18.9, 72.7, 19.3, 73.1)]

    def fake_build_query(bbox):
        observed["bbox"] = bbox
        return "mock query"

    async def fake_fetch(query):
        observed["query"] = query
        return {"elements": [{"type": "node", "id": 51}]}

    def fake_parse(response):
        observed["response"] = response
        return expected_places

    monkeypatch.setattr("app.geo.route_segment_bboxes", fake_route_segment_bboxes)
    monkeypatch.setattr("app.places.build_overpass_query", fake_build_query)
    monkeypatch.setattr("app.places.fetch_overpass", fake_fetch)
    monkeypatch.setattr("app.places.parse_overpass_response", fake_parse)

    result = await discover_places(geometry)

    assert result == expected_places
    assert observed == {
        "geometry": geometry,
        "bbox": (18.9, 72.7, 19.3, 73.1),
        "query": "mock query",
        "response": {"elements": [{"type": "node", "id": 51}]},
    }


@pytest.mark.asyncio
async def test_discover_places_propagates_provider_failure(monkeypatch):
    async def fail_fetch(query):
        raise OverpassUnavailableError("Overpass request timed out.")

    monkeypatch.setattr(
        "app.geo.route_segment_bboxes",
        lambda geometry: [(18.9, 72.7, 19.3, 73.1)],
    )
    monkeypatch.setattr("app.places.build_overpass_query", lambda bbox: "mock query")
    monkeypatch.setattr("app.places.fetch_overpass", fail_fetch)

    geometry = {"type": "LineString", "coordinates": [[72.8, 19.0], [73.0, 19.2]]}
    with pytest.raises(OverpassUnavailableError, match="timed out"):
        await discover_places(geometry)


@pytest.mark.asyncio
async def test_segment_discovery_deduplicates_all_osm_types(monkeypatch, caplog):
    boxes = [(18.9, 72.7, 19.2, 73.0), (18.7, 72.9, 19.0, 73.2)]
    monkeypatch.setattr("app.geo.route_segment_bboxes", lambda geometry: boxes)
    elements = [
        {"type": "node", "id": 1, "lat": 19.0, "lon": 72.9, "tags": {"amenity": "fuel"}},
        {"type": "way", "id": 1, "center": {"lat": 19.0, "lon": 72.9}, "tags": {"amenity": "fuel"}},
        {"type": "relation", "id": 1, "center": {"lat": 19.0, "lon": 72.9}, "tags": {"amenity": "fuel"}},
    ]
    requests = []
    def respond(request):
        requests.append(request)
        return httpx.Response(200, json={"elements": elements[:2] if len(requests) == 1 else elements})

    client_class = httpx.AsyncClient
    monkeypatch.setattr(
        "app.places.httpx.AsyncClient",
        lambda **kwargs: client_class(transport=httpx.MockTransport(respond), **kwargs),
    )
    with caplog.at_level(logging.INFO, logger="app.places"):
        result = await discover_places({"type": "LineString"})
    assert [place.stop_id for place in result] == ["node/1", "way/1", "relation/1"]
    assert len(requests) == 2
    assert all(request.method == "POST" for request in requests)
    assert "18.9,72.7,19.2,73.0" in requests[0].content.decode()
    assert "18.7,72.9,19.0,73.2" in requests[1].content.decode()
    assert any("unique_places=3 completed=True" in record.message for record in caplog.records)


def test_query_keeps_nwr_fuel_and_exact_food_categories():
    query = build_overpass_query((18.9, 72.7, 19.2, 73.0))
    assert 'nwr["amenity"="fuel"]' in query
    assert 'nwr["tourism"="viewpoint"]' in query
    assert 'nwr["tourism"="attraction"]' in query
    assert 'nwr["tourism"="museum"]["historic"]' in query
    pattern = re.search(r'nwr\["amenity"~"([^"]+)"\]', query).group(1)
    assert all(re.search(pattern, value) for value in ("restaurant", "cafe"))
    assert not any(re.search(pattern, value) for value in ("fast_food", "restaurant;bar", "cafeteria"))


@pytest.mark.asyncio
async def test_segment_failure_does_not_return_partial_places_or_request_later_segments(monkeypatch):
    monkeypatch.setattr("app.geo.route_segment_bboxes", lambda geometry: [(18, 72, 19, 73)] * 3)
    requests = []
    def respond(request):
        requests.append(request)
        if len(requests) == 2:
            return httpx.Response(503)
        return httpx.Response(200, json={"elements": [
            {"type": "node", "id": 1, "lat": 19, "lon": 72.9, "tags": {"amenity": "fuel"}},
        ]})

    client_class = httpx.AsyncClient
    monkeypatch.setattr(
        "app.places.httpx.AsyncClient",
        lambda **kwargs: client_class(transport=httpx.MockTransport(respond), **kwargs),
    )
    with pytest.raises(OverpassUnavailableError, match="503"):
        await discover_places({"type": "LineString"})
    assert len(requests) == 2
