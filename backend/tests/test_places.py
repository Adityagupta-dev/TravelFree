import math

import httpx
import pytest

from app.places import (
    OSMPlace,
    OverpassMalformedResponseError,
    OverpassUnavailableError,
    build_overpass_query,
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
    assert 'nwr["amenity"~"restaurant|cafe"](18.6,72.7,19.2,73.3);' in query
    assert 'nwr["tourism"="viewpoint"](18.6,72.7,19.2,73.3);' in query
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
    with pytest.raises(ValueError, match="response must be a dictionary"):
        get_overpass_elements(data)


def test_get_overpass_elements_rejects_missing_elements_key():
    with pytest.raises(ValueError, match="elements.*key"):
        get_overpass_elements({"version": 0.6})


@pytest.mark.parametrize("elements", [None, {}, "not a list", 1])
def test_get_overpass_elements_rejects_non_list_elements(elements):
    with pytest.raises(ValueError, match="elements.*list"):
        get_overpass_elements({"elements": elements})


@pytest.mark.parametrize("elements", [[None], [1], ["element"], [{}, "invalid"]])
def test_get_overpass_elements_rejects_non_dictionary_element(elements):
    with pytest.raises(ValueError, match="Every Overpass element"):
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
    with pytest.raises(ValueError):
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
async def test_fetch_overpass_maps_http_status_error(monkeypatch):
    request = httpx.Request("POST", "https://overpass-api.de/api/interpreter")
    response = httpx.Response(429, request=request)
    error = httpx.HTTPStatusError("Too Many Requests", request=request, response=response)
    client = MockOverpassClient(response=MockOverpassResponse(error=error))
    monkeypatch.setattr("app.places.httpx.AsyncClient", lambda **kwargs: client)

    with pytest.raises(OverpassUnavailableError, match="HTTP status 429"):
        await fetch_overpass("query")


@pytest.mark.asyncio
async def test_fetch_overpass_maps_timeout(monkeypatch):
    client = MockOverpassClient(error=httpx.ReadTimeout("late"))
    monkeypatch.setattr("app.places.httpx.AsyncClient", lambda **kwargs: client)

    with pytest.raises(OverpassUnavailableError, match="timed out"):
        await fetch_overpass("query")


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

    def fake_route_bbox(received_geometry):
        observed["geometry"] = received_geometry
        return (18.9, 72.7, 19.3, 73.1)

    def fake_build_query(bbox):
        observed["bbox"] = bbox
        return "mock query"

    async def fake_fetch(query):
        observed["query"] = query
        return {"elements": [{"type": "node", "id": 51}]}

    def fake_parse(response):
        observed["response"] = response
        return expected_places

    monkeypatch.setattr("app.places.route_bbox", fake_route_bbox)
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
        "app.places.route_bbox",
        lambda geometry: (18.9, 72.7, 19.3, 73.1),
    )
    monkeypatch.setattr("app.places.build_overpass_query", lambda bbox: "mock query")
    monkeypatch.setattr("app.places.fetch_overpass", fail_fetch)

    geometry = {"type": "LineString", "coordinates": [[72.8, 19.0], [73.0, 19.2]]}
    with pytest.raises(OverpassUnavailableError, match="timed out"):
        await discover_places(geometry)
