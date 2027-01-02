import httpx
import pytest

from app import routing


class MockResponse:
    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self.payload


class MockClient:
    def __init__(self, response=None, error=None, **kwargs):
        self.response = response
        self.error = error
        self.request = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def get(self, url, params):
        self.request = (url, params)
        if self.error:
            raise self.error
        return self.response


def valid_response():
    return MockResponse({"routes": [{
        "distance": 590000, "duration": 36000,
        "geometry": {"type": "LineString", "coordinates": [[72.8, 19.0], [73.8, 15.5]]},
    }], "waypoints": [
        {"location": [72.8777, 19.076], "distance": 10},
        {"location": [73.8278, 15.4909], "distance": 20},
    ]})


@pytest.mark.asyncio
async def test_route_parses_osrm_response_and_uses_coordinate_order(monkeypatch):
    client = MockClient(response=valid_response())
    monkeypatch.setattr(routing.httpx, "AsyncClient", lambda **kw: client)
    route = await routing.get_route("Mumbai, India", "Panaji, Goa, India")
    assert route["distance_km"] == 590
    assert route["duration_minutes"] == 600
    assert route["duration_seconds"] == 36000
    assert route["geometry"]["type"] == "LineString"
    assert route["waypoints"][0]["location"] == [72.8777, 19.076]
    assert "72.8777,19.076;73.8278,15.4909" in client.request[0]


@pytest.mark.asyncio
async def test_osrm_timeout_is_reported_as_unavailable(monkeypatch):
    client = MockClient(error=httpx.ReadTimeout("late"))
    monkeypatch.setattr(routing.httpx, "AsyncClient", lambda **kw: client)
    with pytest.raises(routing.RoutingUnavailableError, match="timed out"):
        await routing.get_route("Mumbai", "Panaji")


@pytest.mark.asyncio
async def test_osrm_http_failure_is_reported_as_unavailable(monkeypatch):
    client = MockClient(error=httpx.ConnectError("offline"))
    monkeypatch.setattr(routing.httpx, "AsyncClient", lambda **kw: client)
    with pytest.raises(routing.RoutingUnavailableError, match="unavailable"):
        await routing.get_route("Mumbai", "Panaji")


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [{}, {"routes": []}, {"routes": [{"distance": "x"}]},
                                     {"routes": [{"distance": 1, "duration": 1,
                                                  "geometry": {"type": "Point", "coordinates": [1, 2]}}]}])
async def test_malformed_osrm_response_is_reported(monkeypatch, payload):
    client = MockClient(response=MockResponse(payload))
    monkeypatch.setattr(routing.httpx, "AsyncClient", lambda **kw: client)
    with pytest.raises(routing.RoutingMalformedResponseError):
        await routing.get_route("Mumbai", "Panaji")


def test_unsupported_location_is_rejected():
    with pytest.raises(routing.UnsupportedLocationError, match="supports Mumbai and Panaji"):
        routing.resolve_location("Pune, India")


@pytest.mark.asyncio
async def test_route_distance_via_stop_uses_ordered_coordinates_and_kilometres(monkeypatch):
    client = MockClient(response=MockResponse({
        "routes": [{
            "distance": 625000, "duration": 42000,
            "legs": [
                {"distance": 180000, "duration": 12000},
                {"distance": 445000, "duration": 30000},
            ],
        }],
        "waypoints": [
            {"location": [72.8, 19.0], "distance": 2.0},
            {"location": [73.1001, 18.0001], "distance": 125.5},
            {"location": [73.8, 15.5], "distance": 3.0},
        ],
    }))
    monkeypatch.setattr(routing.httpx, "AsyncClient", lambda **kw: client)

    distance_km = await routing.get_route_distance_via_stop(
        (72.8, 19.0), (73.1, 18.0), (73.8, 15.5)
    )

    assert distance_km.distance_km == 625
    assert distance_km.duration_seconds == 42000
    assert distance_km.origin_to_station_distance_km == 180
    assert distance_km.origin_to_station_duration_seconds == 12000
    assert distance_km.station_to_destination_distance_km == 445
    assert distance_km.station_to_destination_duration_seconds == 30000
    assert distance_km.origin_input_location == (72.8, 19.0)
    assert distance_km.origin_snapped_location == (72.8, 19.0)
    assert distance_km.origin_snap_distance_m == 2.0
    assert distance_km.station_input_location == (73.1, 18.0)
    assert distance_km.station_snapped_location == (73.1001, 18.0001)
    assert distance_km.station_snap_distance_m == 125.5
    assert distance_km.destination_input_location == (73.8, 15.5)
    assert distance_km.destination_snapped_location == (73.8, 15.5)
    assert distance_km.destination_snap_distance_m == 3.0
    assert client.request[0].endswith("72.8,19.0;73.1,18.0;73.8,15.5")
    assert client.request[1] == {"overview": "full", "geometries": "geojson"}


def test_calculate_detour_distance_returns_only_additional_distance():
    assert routing.calculate_detour_distance(625, 590) == 35


def test_calculate_detour_duration_returns_only_additional_seconds():
    assert routing.calculate_detour_duration(42_300, 42_000) == 300


@pytest.mark.parametrize(
    "via_duration,original_duration",
    [(-1, 100), (100, -1), (True, 100), (100, float("inf")), ("100", 50)],
)
def test_calculate_detour_duration_rejects_invalid_durations(via_duration, original_duration):
    with pytest.raises(ValueError):
        routing.calculate_detour_duration(via_duration, original_duration)


@pytest.mark.asyncio
async def test_route_distance_via_stop_maps_network_error(monkeypatch):
    client = MockClient(error=httpx.ConnectError("offline"))
    monkeypatch.setattr(routing.httpx, "AsyncClient", lambda **kw: client)

    with pytest.raises(routing.RoutingUnavailableError, match="unavailable"):
        await routing.get_route_distance_via_stop(
            (72.8, 19.0), (73.1, 18.0), (73.8, 15.5)
        )


@pytest.mark.asyncio
async def test_route_distance_via_stop_maps_http_status_error(monkeypatch):
    request = httpx.Request("GET", "https://router.project-osrm.org/route/v1/driving")
    response = httpx.Response(503, request=request)
    error = httpx.HTTPStatusError("Unavailable", request=request, response=response)
    client = MockClient(error=error)
    monkeypatch.setattr(routing.httpx, "AsyncClient", lambda **kw: client)

    with pytest.raises(routing.RoutingUnavailableError, match="HTTP 503"):
        await routing.get_route_distance_via_stop(
            (72.8, 19.0), (73.1, 18.0), (73.8, 15.5)
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [{}, {"routes": []}, {"routes": [{"distance": "bad"}]},
                                     {"routes": [{"distance": -1}]},
                                     {"routes": [{"distance": float("nan")}]}])
async def test_route_distance_via_stop_rejects_malformed_response(monkeypatch, payload):
    client = MockClient(response=MockResponse(payload))
    monkeypatch.setattr(routing.httpx, "AsyncClient", lambda **kw: client)

    with pytest.raises(routing.RoutingMalformedResponseError):
        await routing.get_route_distance_via_stop(
            (72.8, 19.0), (73.1, 18.0), (73.8, 15.5)
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("waypoints", [None, [], [{}, {}]])
async def test_route_distance_via_stop_rejects_missing_or_wrong_waypoint_count(
    monkeypatch, waypoints
):
    client = MockClient(response=MockResponse({
        "routes": [{
            "distance": 625000, "duration": 42000,
            "legs": [
                {"distance": 180000, "duration": 12000},
                {"distance": 445000, "duration": 30000},
            ],
        }],
        "waypoints": waypoints,
    }))
    monkeypatch.setattr(routing.httpx, "AsyncClient", lambda **kw: client)

    with pytest.raises(routing.RoutingMalformedResponseError, match="waypoint"):
        await routing.get_route_distance_via_stop(
            (72.8, 19.0), (73.1, 18.0), (73.8, 15.5)
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("middle_waypoint", [None, {}, {"distance": "far"},
                                               {"distance": True}, {"distance": -1},
                                               {"distance": float("nan")},
                                               {"distance": float("inf")}])
async def test_route_distance_via_stop_rejects_malformed_station_waypoint(
    monkeypatch, middle_waypoint
):
    client = MockClient(response=MockResponse({
        "routes": [{
            "distance": 625000, "duration": 42000,
            "legs": [
                {"distance": 180000, "duration": 12000},
                {"distance": 445000, "duration": 30000},
            ],
        }],
        "waypoints": [{"distance": 0}, middle_waypoint, {"distance": 0}],
    }))
    monkeypatch.setattr(routing.httpx, "AsyncClient", lambda **kw: client)

    with pytest.raises(routing.RoutingMalformedResponseError, match="waypoint"):
        await routing.get_route_distance_via_stop(
            (72.8, 19.0), (73.1, 18.0), (73.8, 15.5)
        )


@pytest.mark.asyncio
async def test_route_distance_via_stop_exposes_large_snap_distance_without_dropping_station(
    monkeypatch,
):
    client = MockClient(response=MockResponse({
        "routes": [{
            "distance": 625000, "duration": 42000,
            "legs": [
                {"distance": 180000, "duration": 12000},
                {"distance": 445000, "duration": 30000},
            ],
        }],
        "waypoints": [
            {"location": [72.8, 19.0], "distance": 0},
            {"location": [73.1, 18.0], "distance": 12000.0},
            {"location": [73.8, 15.5], "distance": 0},
        ],
    }))
    monkeypatch.setattr(routing.httpx, "AsyncClient", lambda **kw: client)

    result = await routing.get_route_distance_via_stop(
        (72.8, 19.0), (73.1, 18.0), (73.8, 15.5)
    )

    assert result.distance_km == 625
    assert result.station_snap_distance_m == 12000.0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "waypoints",
    [
        [{"location": [72.8, 19.0], "distance": 1},
         {"location": [73.1, 18.0], "distance": 2}],
        [{"location": [72.8, 19.0], "distance": 1},
         {"location": [73.1, 18.0], "distance": 2},
         {"location": [73.8, 15.5], "distance": 3},
         {"location": [73.9, 15.6], "distance": 4}],
        [{"location": [72.8, 19.0], "distance": 1},
         "bad waypoint",
         {"location": [73.8, 15.5], "distance": 3}],
    ],
)
async def test_route_distance_via_stop_validates_waypoint_count_and_objects(
    monkeypatch, waypoints
):
    client = MockClient(response=MockResponse({
        "routes": [{
            "distance": 625000, "duration": 42000,
            "legs": [
                {"distance": 180000, "duration": 12000},
                {"distance": 445000, "duration": 30000},
            ],
        }],
        "waypoints": waypoints,
    }))
    monkeypatch.setattr(routing.httpx, "AsyncClient", lambda **kw: client)

    with pytest.raises(routing.RoutingMalformedResponseError):
        await routing.get_route_distance_via_stop(
            (72.8, 19.0), (73.1, 18.0), (73.8, 15.5)
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("duration", [None, "slow", True, -1, float("nan"), float("inf")])
async def test_route_distance_via_stop_rejects_malformed_duration(monkeypatch, duration):
    route = {"distance": 625000}
    if duration is not None:
        route["duration"] = duration
    client = MockClient(response=MockResponse({
        "routes": [route],
        "waypoints": [
            {"location": [72.8, 19.0], "distance": 1},
            {"location": [73.1, 18.0], "distance": 2},
            {"location": [73.8, 15.5], "distance": 3},
        ],
    }))
    monkeypatch.setattr(routing.httpx, "AsyncClient", lambda **kw: client)

    with pytest.raises(routing.RoutingMalformedResponseError, match="malformed"):
        await routing.get_route_distance_via_stop(
            (72.8, 19.0), (73.1, 18.0), (73.8, 15.5)
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("legs", [None, [], [{}], [{}, {}, {}]])
async def test_route_distance_via_stop_rejects_missing_or_wrong_leg_count(monkeypatch, legs):
    client = MockClient(response=MockResponse({
        "routes": [{"distance": 625000, "duration": 42000, "legs": legs}],
        "waypoints": [
            {"location": [72.8, 19.0], "distance": 1},
            {"location": [73.1, 18.0], "distance": 2},
            {"location": [73.8, 15.5], "distance": 3},
        ],
    }))
    monkeypatch.setattr(routing.httpx, "AsyncClient", lambda **kw: client)

    with pytest.raises(routing.RoutingMalformedResponseError):
        await routing.get_route_distance_via_stop(
            (72.8, 19.0), (73.1, 18.0), (73.8, 15.5)
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_leg",
    [
        None,
        "leg",
        {"duration": 10},
        {"distance": 10},
        {"distance": True, "duration": 10},
        {"distance": 10, "duration": False},
        {"distance": "10", "duration": 10},
        {"distance": 10, "duration": "10"},
        {"distance": float("nan"), "duration": 10},
        {"distance": 10, "duration": float("inf")},
        {"distance": -1, "duration": 10},
        {"distance": 10, "duration": -1},
    ],
)
async def test_route_distance_via_stop_rejects_malformed_leg_metrics(monkeypatch, bad_leg):
    client = MockClient(response=MockResponse({
        "routes": [{
            "distance": 625000, "duration": 42000,
            "legs": [bad_leg, {"distance": 445000, "duration": 30000}],
        }],
        "waypoints": [
            {"location": [72.8, 19.0], "distance": 1},
            {"location": [73.1, 18.0], "distance": 2},
            {"location": [73.8, 15.5], "distance": 3},
        ],
    }))
    monkeypatch.setattr(routing.httpx, "AsyncClient", lambda **kw: client)

    with pytest.raises(routing.RoutingMalformedResponseError):
        await routing.get_route_distance_via_stop(
            (72.8, 19.0), (73.1, 18.0), (73.8, 15.5)
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "coordinates",
    [
        ((181, 19), (73, 18), (74, 15)),
        ((72, 91), (73, 18), (74, 15)),
        ((72, 19), (True, 18), (74, 15)),
        ((72, 19), (73, float("inf")), (74, 15)),
        ((72, 19), (73,), (74, 15)),
    ],
)
async def test_route_distance_via_stop_rejects_invalid_coordinates(coordinates):
    with pytest.raises(ValueError):
        await routing.get_route_distance_via_stop(*coordinates)


@pytest.mark.parametrize(
    "via_distance,original_distance",
    [(-1, 100), (100, -1), (True, 100), (100, float("inf")), ("100", 50)],
)
def test_calculate_detour_distance_rejects_invalid_distances(via_distance, original_distance):
    with pytest.raises(ValueError):
        routing.calculate_detour_distance(via_distance, original_distance)


def valid_table_payload():
    return {
        "code": "Ok",
        "distances": [[0, 1000, None], [1200, 0, 3000]],
        "durations": [[0, 60, None], [70, 0, 180]],
        "sources": [
            {"location": [72.8, 19.0], "distance": 2.0},
            {"location": [73.1, 18.0]},
        ],
        "destinations": [
            {"location": [73.1, 18.0], "distance": 3.0},
            {"location": [73.8, 15.5]},
            {"location": [74.0, 15.0]},
        ],
    }


@pytest.mark.asyncio
async def test_get_route_table_uses_requested_indices_and_parses_typed_values(monkeypatch):
    client = MockClient(response=MockResponse(valid_table_payload()))
    monkeypatch.setattr(routing.httpx, "AsyncClient", lambda **kw: client)

    table = await routing.get_route_table(
        [(72.8, 19.0), (73.1, 18.0), (73.8, 15.5), (74.0, 15.0)],
        [0, 1],
        [1, 2, 3],
    )

    assert client.request[0].startswith(routing.OSRM_TABLE_URL + "/")
    assert client.request[1] == {
        "sources": "0;1",
        "destinations": "1;2;3",
        "annotations": "distance,duration",
    }
    assert "fallback_speed" not in client.request[1]
    assert table.distances_km == ((0.0, 1.0, None), (1.2, 0.0, 3.0))
    assert table.durations_seconds == ((0.0, 60.0, None), (70.0, 0.0, 180.0))
    assert table.sources[0].location == (72.8, 19.0)
    assert table.sources[0].snap_distance_m == 2.0
    assert table.sources[1].snap_distance_m is None
    assert table.destinations[0].location == (73.1, 18.0)


@pytest.mark.parametrize(
    ("key", "payload"),
    [
        ("distances", [[0, 1], [2, 3]]),
        ("distances", [[0, 1, 2]]),
        ("durations", [[0, 1], [2, 3], [4, 5]]),
        ("durations", [[0, 1, 2], [3, 4]]),
    ],
)
def test_route_table_parser_rejects_wrong_matrix_dimensions(key, payload):
    data = valid_table_payload()
    data[key] = payload
    with pytest.raises(routing.RoutingMalformedResponseError, match="malformed Table"):
        routing.parse_route_table_response(data, source_count=2, destination_count=3)


@pytest.mark.parametrize(
    "cell",
    [True, "12", -1, float("nan"), float("inf"), -float("inf")],
)
@pytest.mark.parametrize("key", ["distances", "durations"])
def test_route_table_parser_rejects_invalid_non_null_cells(key, cell):
    data = valid_table_payload()
    data[key][0][0] = cell
    with pytest.raises(routing.RoutingMalformedResponseError):
        routing.parse_route_table_response(data, source_count=2, destination_count=3)


@pytest.mark.parametrize(
    "key,value",
    [
        ("sources", []),
        ("sources", [{"location": [72.8, 19.0]}]),
        ("sources", [{"location": [72.8, 19.0]}, {"location": [73.0, 18.0]}, {}]),
        ("destinations", []),
        ("destinations", [{"location": [73.1, 18.0]}]),
        ("destinations", [{"location": [73.1, 18.0]}, {"location": [73.8, 15.5]}, "bad"]),
    ],
)
def test_route_table_parser_rejects_wrong_waypoint_counts_and_shapes(key, value):
    data = valid_table_payload()
    data[key] = value
    with pytest.raises(routing.RoutingMalformedResponseError):
        routing.parse_route_table_response(data, source_count=2, destination_count=3)


@pytest.mark.parametrize(
    "waypoint",
    [
        {},
        {"location": [181, 19]},
        {"location": [72.8, True]},
        {"location": [72.8]},
        {"location": [72.8, 19.0], "distance": True},
        {"location": [72.8, 19.0], "distance": -1},
        {"location": [72.8, 19.0], "distance": float("nan")},
    ],
)
def test_route_table_parser_rejects_malformed_waypoints(waypoint):
    data = valid_table_payload()
    data["sources"][0] = waypoint
    with pytest.raises(routing.RoutingMalformedResponseError):
        routing.parse_route_table_response(data, source_count=2, destination_count=3)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error,match",
    [
        (httpx.ReadTimeout("late"), "timed out"),
        (httpx.ConnectError("offline"), "unavailable"),
    ],
)
async def test_get_route_table_maps_timeout_and_request_errors(monkeypatch, error, match):
    client = MockClient(error=error)
    monkeypatch.setattr(routing.httpx, "AsyncClient", lambda **kw: client)
    with pytest.raises(routing.RoutingUnavailableError, match=match):
        await routing.get_route_table([(72.8, 19), (73.8, 15)], [0], [1])


@pytest.mark.asyncio
async def test_get_route_table_maps_http_status_error(monkeypatch):
    request = httpx.Request("GET", "https://router.project-osrm.org/table/v1/driving")
    response = httpx.Response(503, request=request)
    client = MockClient(
        error=httpx.HTTPStatusError("Unavailable", request=request, response=response)
    )
    monkeypatch.setattr(routing.httpx, "AsyncClient", lambda **kw: client)
    with pytest.raises(routing.RoutingUnavailableError, match="HTTP 503"):
        await routing.get_route_table([(72.8, 19), (73.8, 15)], [0], [1])


@pytest.mark.asyncio
async def test_get_route_table_maps_invalid_json(monkeypatch):
    class InvalidJsonResponse(MockResponse):
        def json(self):
            raise ValueError("invalid JSON")

    client = MockClient(response=InvalidJsonResponse(None))
    monkeypatch.setattr(routing.httpx, "AsyncClient", lambda **kw: client)
    with pytest.raises(routing.RoutingMalformedResponseError, match="invalid JSON"):
        await routing.get_route_table([(72.8, 19), (73.8, 15)], [0], [1])


@pytest.mark.parametrize("code", ["NoTable", "NotImplemented", "Error"])
def test_route_table_parser_maps_osrm_service_codes(code):
    data = valid_table_payload()
    data["code"] = code
    with pytest.raises(routing.RoutingUnavailableError, match=code):
        routing.parse_route_table_response(data, source_count=2, destination_count=3)


@pytest.mark.asyncio
async def test_get_route_table_rejects_invalid_coordinates_and_indices():
    with pytest.raises(ValueError):
        await routing.get_route_table([(181, 19), (73.8, 15)], [0], [1])
    with pytest.raises(ValueError):
        await routing.get_route_table([(72.8, 19), (73.8, 15)], [True], [1])
    with pytest.raises(ValueError):
        await routing.get_route_table([(72.8, 19), (73.8, 15)], [0], [2])


@pytest.mark.asyncio
@pytest.mark.parametrize("pair", [
    [], [1], [1, 2, 3], ["1", 2], [True, 2], [1, None], [181, 0], [-181, 0],
    [0, 91], [0, -91], [float("inf"), 0], [0, float("nan")], [0, -float("inf")],
])
async def test_bad_interior_route_position_is_a_provider_error(monkeypatch, pair):
    response = valid_response()
    response.payload["routes"][0]["geometry"]["coordinates"].insert(1, pair)
    monkeypatch.setattr(routing.httpx, "AsyncClient", lambda **kw: MockClient(response))
    with pytest.raises(routing.RoutingMalformedResponseError):
        await routing.get_route("Mumbai", "Panaji")


@pytest.mark.asyncio
async def test_network_error_details_are_private(monkeypatch, caplog):
    error = httpx.ConnectError("private network information")
    monkeypatch.setattr(routing.httpx, "AsyncClient", lambda **kw: MockClient(error=error))
    with pytest.raises(routing.RoutingUnavailableError) as caught:
        await routing.get_route("Mumbai", "Panaji")
    assert "private network information" not in str(caught.value) + caplog.text


# Approximately 1,250 m then 2,250 m along latitude 18.
ORDERED_POINTS = [(72, 18), (72.0118, 18), (72.03305, 18)]


def ordered_payload():
    return {
        "code": "Ok",
        "routes": [{"distance": 3500, "duration": 420,
                    "geometry": {"type": "LineString", "coordinates": ORDERED_POINTS.copy()},
                    "legs": [
            {"distance": 1250, "duration": 120}, {"distance": 2250, "duration": 300},
        ]}],
        "waypoints": [{"location": [lon, 18], "distance": 1} for lon, _ in ORDERED_POINTS],
    }


@pytest.mark.asyncio
async def test_ordered_route_uses_one_route_request_and_preserves_leg_order(monkeypatch):
    client = MockClient(response=MockResponse(ordered_payload()))
    monkeypatch.setattr(routing.httpx, "AsyncClient", lambda **kw: client)
    result = await routing.get_ordered_route(ORDERED_POINTS)
    assert result.distances_km == (1.25, 2.25)
    assert result.duration_seconds == 420
    assert result.geometry.coordinates == ORDERED_POINTS
    assert client.request == (f"{routing.OSRM_URL}/72.0,18.0;72.0118,18.0;72.03305,18.0",
                              {"overview": "full", "geometries": "geojson", "alternatives": "false", "steps": "false"})


@pytest.mark.asyncio
@pytest.mark.parametrize("mutation", [
    lambda p: p.update(code="NoRoute"), lambda p: p.update(routes=[]),
    lambda p: p["routes"][0]["legs"].pop(), lambda p: p["waypoints"].pop(),
    lambda p: p["routes"][0].update(distance=4500),
    lambda p: p["routes"][0].update(duration=425),
    lambda p: p["routes"][0].update(duration=-1),
    lambda p: p["routes"][0].pop("geometry"),
    lambda p: p["routes"][0]["geometry"].update(type="Polygon"),
    lambda p: p["routes"][0]["geometry"].update(coordinates=ORDERED_POINTS[::2]),
    lambda p: p["routes"][0]["geometry"]["coordinates"].reverse(),
    lambda p: p["routes"][0]["geometry"]["coordinates"].insert(1, [73, 95]),
    lambda p: p["routes"][0]["geometry"]["coordinates"].insert(1, [float("nan"), 18]),
    lambda p: p["waypoints"][1].update(location=[0, 91]),
    lambda p: p["routes"][0]["legs"][0].update(distance=False),
    lambda p: p["routes"][0]["legs"][0].update(distance=-1),
    lambda p: p["routes"][0]["legs"][1].update(duration=float("nan")),
    lambda p: p["routes"][0]["legs"][1].update(distance=None),
])
async def test_reject_inconsistent_ordered_route(monkeypatch, mutation):
    payload = ordered_payload()
    mutation(payload)
    monkeypatch.setattr(routing.httpx, "AsyncClient", lambda **kw: MockClient(MockResponse(payload)))
    with pytest.raises(routing.RoutingMalformedResponseError):
        await routing.get_ordered_route(ORDERED_POINTS)


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [httpx.ReadTimeout("private"), httpx.ConnectError("private"), OSError("private")])
async def test_ordered_route_transport_failure_is_sanitized(monkeypatch, error):
    monkeypatch.setattr(routing.httpx, "AsyncClient", lambda **kw: MockClient(error=error))
    with pytest.raises(routing.RoutingUnavailableError) as caught:
        await routing.get_ordered_route([(72, 18), (73, 18)])
    assert "private" not in str(caught.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("mutation", [
    lambda w: w.reverse(),
    lambda w: w[1].update(location=[72.0138, 18], distance=212),
    lambda w: w[1].update(location=[72.0128, 18], distance=1),
    lambda w: w[1].update(distance=151),
    lambda w: w[1].update(location=[72.01325, 18], distance=150),
])
async def test_reject_untrusted_ordered_snaps(monkeypatch, mutation):
    payload = ordered_payload()
    mutation(payload["waypoints"])
    monkeypatch.setattr(routing.httpx, "AsyncClient", lambda **kw: MockClient(MockResponse(payload)))
    with pytest.raises(routing.RoutingMalformedResponseError):
        await routing.get_ordered_route(ORDERED_POINTS)


@pytest.mark.asyncio
async def test_ordered_nearby_road_snap_is_allowed(monkeypatch):
    payload = ordered_payload()
    requested = [ORDERED_POINTS[0], (72.0113, 18), ORDERED_POINTS[2]]
    payload["waypoints"][1].update(distance=53)
    monkeypatch.setattr(routing.httpx, "AsyncClient", lambda **kw: MockClient(MockResponse(payload)))
    result = await routing.get_ordered_route(requested)
    assert result.distances_km == (1.25, 2.25)


@pytest.mark.asyncio
async def test_decimal_metres_consistent_across_route_table_and_legs(monkeypatch):
    response = valid_response()
    response.payload["routes"][0]["distance"] = 70000.3
    monkeypatch.setattr(routing.httpx, "AsyncClient", lambda **kw: MockClient(response))
    base = await routing.get_route("Mumbai", "Panaji")
    assert base["distance_km"] == 70.0003

    table = valid_table_payload()
    table["distances"][0] = [70000.3, 139999.7, None]
    parsed = routing.parse_route_table_response(table, source_count=2, destination_count=3)
    assert parsed.distances_km[0] == (70.0003, 139.9997, None)

    payload = ordered_payload()
    payload["routes"][0].update(distance=139999.7, legs=[
        {"distance": 70000.3, "duration": 120}, {"distance": 69999.4, "duration": 300},
    ])
    response = MockResponse(payload)
    points = [(72, 18), (72.661, 18), (73.322, 18)]
    payload["waypoints"] = [dict(location=point, distance=0) for point in points]
    payload["routes"][0]["geometry"]["coordinates"] = points
    assert (await routing.get_ordered_route(points)).distances_km == (70.0003, 69.9994)
    via = await routing.get_route_distance_via_stop(*points)
    assert via.distance_km == 139.9997
    assert via.origin_to_station_distance_km == 70.0003
    assert via.station_to_destination_distance_km == 69.9994


async def parse_drive(monkeypatch, points, line, metres, seconds):
    route = dict(distance=sum(metres), duration=sum(seconds),
                 geometry=dict(type="LineString", coordinates=line),
                 legs=[dict(distance=m, duration=s) for m, s in zip(metres, seconds, strict=True)])
    payload = dict(code="Ok", routes=[route], waypoints=[dict(location=p, distance=0) for p in points])
    monkeypatch.setattr(routing.httpx, "AsyncClient", lambda **kw: MockClient(MockResponse(payload)))
    return await routing.get_ordered_route(points)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["short", "excursion", "permutation", "reuse", "zero_leg", "zero_total"])
async def test_reject_impossible_drives_even_when_totals_agree(monkeypatch, case):
    a, b, c = ORDERED_POINTS
    points = line = [a, b, c]
    distances, times = [1250, 2250], [120, 300]
    if case == "short":
        points = line = [a, (73, 18), (74, 18)]
    elif case == "excursion":
        line = [a, (0, 0), b, c]
    elif case == "permutation":
        mid = (72.02124, 18)
        points, line = [a, b, mid, c], [a, mid, b, c]
        distances, times = [1250, 1000, 1250], [120, 100, 120]
    elif case == "reuse":
        points = [a, b, (72.01181, 18), c]
        distances, times = [1250, 500, 2250], [120, 50, 300]
    elif case == "zero_leg":
        times = [0, 300]
    else:
        times = [0, 0]
    with pytest.raises(routing.RoutingMalformedResponseError):
        await parse_drive(monkeypatch, points, line, distances, times)


@pytest.mark.asyncio
@pytest.mark.parametrize("loop", [False, True])
async def test_repeated_snap_requires_geometry_only_for_real_travel(monkeypatch, loop):
    a, b, c = ORDERED_POINTS
    line = [a, b, (72.01416, 18), b, c] if loop else [a, b, c]
    route = await parse_drive(monkeypatch, [a, b, b, c], line,
                              [1250, 500 if loop else 0, 2250], [120, 50 if loop else 0, 300])
    assert route.distances_km[1] == (0.5 if loop else 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("metres,offset", [(100, 2), (5000, 50)])
async def test_geometry_tolerance_on_dense_line(monkeypatch, metres, offset):
    a = (72, 18)
    def line(length):
        return [routing._GEOD.fwd(*a, 90, length * i / 4000)[:2] for i in range(4001)]
    inside = line(metres + offset - 0.01)
    await parse_drive(monkeypatch, [a, inside[-1]], inside, [metres], [100])
    for direction in (-1, 1):
        outside = line(metres + direction * (offset + 0.01))
        with pytest.raises(routing.RoutingMalformedResponseError):
            await parse_drive(monkeypatch, [a, outside[-1]], outside, [metres], [100])


@pytest.mark.asyncio
async def test_small_leg_rounding_allowances_cannot_hide_total_error(monkeypatch):
    points = [routing._GEOD.fwd(72, 18, 90, i * 51.5)[:2] for i in range(4)]
    with pytest.raises(routing.RoutingMalformedResponseError, match="invalid combined route"):
        await parse_drive(monkeypatch, points, points, [50] * 3, [5] * 3)
