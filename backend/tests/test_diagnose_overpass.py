import json
import sys

import httpx
import pytest
from pyproj import Geod

from scripts import diagnose_overpass as diagnostic
from app.geo import route_segment_bboxes
from app.places import OVERPASS_TIMEOUT_SECONDS, OVERPASS_URL, build_overpass_query
from scripts.diagnose_overpass import (
    build_diagnostic_query,
    parse_args,
    run_diagnostic,
    validate_endpoint,
)


BBOX = (18.9, 72.7, 19.2, 73.0)
GEOMETRY = {"type": "LineString", "coordinates": [[72.8777, 19.076], [73.8278, 15.4909]]}
CUSTOM_ENDPOINT = "https://example.org/api/interpreter"
USER_AGENT = "TravelFree/0.1 (contact: gaditya.dev03@gmail.com)"


def test_small_bbox_is_two_kilometres_square_at_first_coordinate():
    bbox = diagnostic.small_bbox_from_geometry(GEOMETRY)
    south, west, north, east = bbox
    lon, lat = GEOMETRY["coordinates"][0]
    assert south < lat < north
    assert west < lon < east
    geod = Geod(ellps="WGS84")
    assert geod.inv(west, lat, east, lat)[2] == pytest.approx(2000, abs=1)
    assert geod.inv(lon, south, lon, north)[2] == pytest.approx(2000, abs=1)
    assert bbox != diagnostic.small_bbox_from_geometry({
        "type": "LineString", "coordinates": list(reversed(GEOMETRY["coordinates"]))
    })
    query = build_diagnostic_query(bbox, "fuel-only")
    assert f'nwr["amenity"="fuel"]({south},{west},{north},{east});' in query
    assert query.endswith("out center tags;")
    assert "restaurant" not in query and "viewpoint" not in query


@pytest.mark.parametrize("geometry", [
    {}, {"type": "Point", "coordinates": [72, 19]},
    {"type": "LineString", "coordinates": [[72, 91], [73, 19]]},
    {"type": "LineString", "coordinates": [[179.999, 19], [179, 19]]},
])
def test_small_bbox_rejects_invalid_or_wrapping_geometry(geometry):
    with pytest.raises(ValueError):
        diagnostic.small_bbox_from_geometry(geometry)


@pytest.mark.parametrize("failure", ["timeout", "status"])
@pytest.mark.asyncio
async def test_small_bbox_reports_failure_without_retry(failure):
    requests = []

    def respond(request):
        requests.append(request)
        assert str(request.url) == OVERPASS_URL
        assert request.headers["user-agent"] == USER_AGENT
        assert all(v == OVERPASS_TIMEOUT_SECONDS for v in request.extensions["timeout"].values())
        if failure == "timeout":
            raise httpx.ReadTimeout("private detail", request=request)
        return httpx.Response(502, text="private response")

    result = await run_diagnostic(
        diagnostic.small_bbox_from_geometry(GEOMETRY), "fuel-only",
        spatial_mode="small-bbox", transport=httpx.MockTransport(respond),
    )
    assert len(requests) == 1
    assert result.exception_class == ("ReadTimeout" if failure == "timeout" else "HTTPStatusError")
    assert result.http_status == (None if failure == "timeout" else 502)
    assert result.returned_elements is None
    assert result.parsed_fuel_stations is None
    assert "private" not in repr(result)


def test_small_bbox_cli_uses_first_coordinate_and_requires_fuel_mode(tmp_path, monkeypatch, capsys):
    route = tmp_path / "route.json"
    route.write_text(json.dumps(GEOMETRY), encoding="utf-8")
    args = ["--spatial-mode", "small-bbox", "--geometry-file", str(route)]
    with pytest.raises(SystemExit):
        parse_args(["--mode", "current", *args])
    monkeypatch.setattr(sys, "argv", ["diagnose_overpass", "--mode", "fuel-only", *args])
    expected = diagnostic.small_bbox_from_geometry(GEOMETRY)
    run = diagnostic.run_diagnostic
    requests = []

    async def mocked_run(bbox, mode, **kwargs):
        assert bbox == expected
        assert kwargs["spatial_mode"] == "small-bbox"
        def respond(request):
            requests.append(request)
            assert request.content.decode() == build_diagnostic_query(expected, "fuel-only")
            return httpx.Response(200, json={"elements": []})
        return await run(bbox, mode, **kwargs, transport=httpx.MockTransport(respond))

    monkeypatch.setattr(diagnostic, "run_diagnostic", mocked_run)
    monkeypatch.setattr(diagnostic, "route_segment_bboxes", lambda *a, **k: pytest.fail("Unexpected segmentation"))
    assert diagnostic.main() == 0
    assert len(requests) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["spatial_mode"] == "small-bbox"
    assert result["http_status"] == 200
    assert result["parsed_fuel_stations"] == 0


def test_cli_endpoint_defaults_and_override():
    args = ["--mode", "fuel-only", "--geometry-file", "route.json"]
    assert parse_args(args).endpoint == OVERPASS_URL
    assert parse_args([*args, "--endpoint", CUSTOM_ENDPOINT]).endpoint == CUSTOM_ENDPOINT
    assert parse_args(args).segment_length_km == 60
    assert parse_args([*args, "--segment-length-km", "20"]).segment_length_km == 20


@pytest.mark.parametrize("length", ["0", "-1", "nan", "inf", "1e309", "abc"])
def test_invalid_segment_lengths_are_rejected(length):
    with pytest.raises(SystemExit) as caught:
        parse_args(["--mode", "fuel-only", "--geometry-file", "route.json",
                    "--segment-length-km", length])
    assert caught.value.code == 2


@pytest.mark.parametrize("length, expected_bbox", [
    (None, (18.519183586398164, 72.83014324391314, 19.12122074976084, 73.063560090362)),
    (20, (18.86027053290281, 72.83014324391314, 19.12122074976084, 72.97146783948999)),
])
def test_cli_uses_same_geometry_with_selected_segment_length(
    tmp_path, monkeypatch, capsys, length, expected_bbox
):
    # This small synthetic route is independent of any saved live route.
    geometry_file = tmp_path / "route.json"
    geometry_file.write_text(json.dumps({"geometry": GEOMETRY}), encoding="utf-8")
    argv = ["diagnose_overpass", "--mode", "fuel-only", "--geometry-file", str(geometry_file),
            "--endpoint", CUSTOM_ENDPOINT]
    if length is not None:
        argv.extend(["--segment-length-km", str(length)])
    monkeypatch.setattr(sys, "argv", argv)
    observed = []
    run = diagnostic.run_diagnostic

    async def mocked_run(bbox, mode, *, endpoint, **kwargs):
        observed.append(bbox)
        def respond(request):
            assert str(request.url) == CUSTOM_ENDPOINT
            assert request.content.decode() == build_diagnostic_query(bbox, "fuel-only")
            return httpx.Response(502, text="private response")
        return await run(bbox, mode, endpoint=endpoint, transport=httpx.MockTransport(respond))

    monkeypatch.setattr(diagnostic, "run_diagnostic", mocked_run)
    assert diagnostic.main() == 1
    assert len(observed) == 1
    assert observed[0] == pytest.approx(expected_bbox, abs=1e-8)
    output = json.loads(capsys.readouterr().out)
    assert output["mode"] == "fuel-only"
    assert output["http_status"] == 502
    assert output["exception_class"] == "HTTPStatusError"
    assert "private response" not in str(output)


def test_around_query_uses_latitude_longitude_and_is_deterministic():
    coordinates = [(72.8777, 19.076), (72.88394, 19.072959)]
    query = diagnostic.build_around_query(coordinates, "fuel-only", 5150)
    assert query == (
        '[out:json][timeout:25];\n'
        'nwr["amenity"="fuel"](around:5150,19.076000,72.877700,19.072959,72.883940);\n'
        'out center tags;'
    )
    assert diagnostic.build_around_query(coordinates, "fuel-only", 5150) == query
    current = diagnostic.build_around_query(coordinates, "current", 5150)
    assert 'nwr["amenity"~"^(restaurant|cafe)$"](around:5150,' in current
    assert 'nwr["tourism"="viewpoint"](around:5150,' in current


def test_simplification_preserves_first_segment_endpoints():
    from app.geo import geojson_to_linestring, project_geometry
    from pyproj import Transformer
    from shapely.ops import substring

    geometry = {"type": "LineString", "coordinates": [
        [72.8777, 19.076], [72.8827, 19.0761], [72.8877, 19.076],
        [72.8977, 19.076],
    ]}
    projected = project_geometry(geojson_to_linestring(geometry))
    first = substring(projected, 0, projected.length / 2)
    inverse = Transformer.from_crs(32643, 4326, always_xy=True)
    expected_start = inverse.transform(*first.coords[0])
    expected_end = inverse.transform(*first.coords[-1])
    coordinates = diagnostic.simplified_first_segment(geometry, 2, 100)
    assert coordinates[0] == pytest.approx(expected_start)
    assert coordinates[-1] == pytest.approx(expected_end)
    assert len(coordinates) == 2


@pytest.mark.parametrize("coordinates", [
    [], [(72, 19)], [(72, 19)] * (diagnostic.MAX_AROUND_COORDINATES + 1),
    [(181, 19), (72, 19)], [(72, 91), (72, 19)],
    [(float("nan"), 19), (72, 19)], [(72, float("inf")), (72, 19)],
    [(True, 19), (72, 19)], [("72", 19), (72, 19)],
    [(72, 19), (72.00000001, 19)], [(72,), (73, 19)],
])
def test_around_rejects_invalid_coordinates_and_limits(coordinates):
    with pytest.raises(ValueError):
        diagnostic.build_around_query(coordinates, "fuel-only", 5150)


@pytest.mark.parametrize("flag, value", [
    ("--simplification-tolerance-m", "-1"),
    ("--simplification-tolerance-m", "nan"),
    ("--simplification-tolerance-m", "inf"),
    ("--around-radius-m", "0"),
    ("--around-radius-m", "nan"),
])
def test_invalid_around_options_rejected(flag, value):
    with pytest.raises(SystemExit) as caught:
        parse_args(["--mode", "fuel-only", "--geometry-file", "route.json", flag, value])
    assert caught.value.code == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("spatial_mode", ["bbox", "around"])
async def test_spatial_modes_preserve_provider_and_timeout(spatial_mode):
    coordinates = [(72.8777, 19.076), (72.88394, 19.072959)]
    requests = []

    def respond(request):
        requests.append(request)
        assert str(request.url) == CUSTOM_ENDPOINT
        assert request.headers["user-agent"] == USER_AGENT
        assert all(v == OVERPASS_TIMEOUT_SECONDS for v in request.extensions["timeout"].values())
        expected = (build_diagnostic_query(BBOX, "fuel-only") if spatial_mode == "bbox"
                    else diagnostic.build_around_query(coordinates, "fuel-only", 5150))
        assert request.content.decode() == expected
        return httpx.Response(200, json={"elements": [
            {"type": "node", "id": 1, "lat": 19, "lon": 72, "tags": {"amenity": "fuel"}}
        ]})

    result = await run_diagnostic(
        BBOX, "fuel-only", endpoint=CUSTOM_ENDPOINT, spatial_mode=spatial_mode,
        around_coordinates=coordinates if spatial_mode == "around" else None,
        transport=httpx.MockTransport(respond),
    )
    assert len(requests) == 1
    assert result.spatial_mode == spatial_mode
    assert result.simplified_coordinate_count == (2 if spatial_mode == "around" else None)
    assert result.http_status == 200
    assert result.parsed_fuel_stations == 1


def test_cli_around_uses_saved_geometry_and_no_production_changes(tmp_path, monkeypatch, capsys):
    geometry_file = tmp_path / "route.json"
    geometry_file.write_text(json.dumps(GEOMETRY), encoding="utf-8")
    monkeypatch.setattr(sys, "argv", [
        "diagnose_overpass", "--mode", "fuel-only", "--geometry-file", str(geometry_file),
        "--spatial-mode", "around", "--segment-length-km", "20",
    ])
    run = diagnostic.run_diagnostic
    requests = []

    async def mocked_run(bbox, mode, **kwargs):
        assert bbox == route_segment_bboxes(GEOMETRY, segment_length_m=20000)[0]
        assert kwargs["segment_length_km"] == 20
        assert kwargs["spatial_mode"] == "around"
        assert kwargs["simplification_tolerance_m"] == 100
        assert kwargs["around_radius_m"] == 5150
        def respond(request):
            requests.append(request)
            assert str(request.url) == OVERPASS_URL
            assert b"(around:5150," in request.content
            return httpx.Response(200, json={"elements": []})
        return await run(bbox, mode, **kwargs, transport=httpx.MockTransport(respond))

    monkeypatch.setattr(diagnostic, "run_diagnostic", mocked_run)
    assert diagnostic.main() == 0
    assert len(requests) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["spatial_mode"] == "around"
    assert result["segment_length_km"] == 20
    assert result["simplified_coordinate_count"] >= 2


@pytest.mark.parametrize("endpoint", [
    "", "example.org/api", "ftp://example.org/api", "https:///api",
    "https://example.org:bad/api", "https://example.org:99999/api",
    "https://user:secret@example.org/api", "https://example.org/api?token=secret",
    "https://example.org/api#secret", "https://example.org/\napi",
    "https://example.org\\\\other/api",
])
def test_invalid_endpoints_rejected_without_echoing_secrets(endpoint, capsys):
    with pytest.raises(ValueError) as caught:
        validate_endpoint(endpoint)
    assert "secret" not in str(caught.value)
    with pytest.raises(SystemExit) as exited:
        parse_args(["--mode", "current", "--geometry-file", "route.json", "--endpoint", endpoint])
    assert exited.value.code == 2
    assert "secret" not in capsys.readouterr().err


@pytest.mark.parametrize("endpoint", ["http://localhost:8080/api/interpreter", CUSTOM_ENDPOINT])
def test_http_and_https_endpoints_are_accepted(endpoint):
    assert validate_endpoint(endpoint) == endpoint


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["current", "fuel-only"])
async def test_custom_endpoint_preserves_query_timeout_and_headers(mode):
    requests = []

    def respond(request):
        requests.append(request)
        assert str(request.url) == CUSTOM_ENDPOINT
        assert request.method == "POST"
        assert request.content.decode() == build_diagnostic_query(BBOX, mode)
        assert request.headers["user-agent"] == USER_AGENT
        assert request.headers["accept"] == "application/json"
        assert all(value == OVERPASS_TIMEOUT_SECONDS for value in request.extensions["timeout"].values())
        return httpx.Response(200, json={"elements": []})

    result = await run_diagnostic(
        BBOX, mode, endpoint=CUSTOM_ENDPOINT, transport=httpx.MockTransport(respond)
    )
    assert len(requests) == 1
    assert result.http_status == 200
    assert result.exception_class is None
    assert result.parsed_fuel_stations == 0
    assert CUSTOM_ENDPOINT not in repr(result)


@pytest.mark.asyncio
async def test_custom_endpoint_failure_is_reported_without_retry():
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(502, text="private response")

    result = await run_diagnostic(
        BBOX, "fuel-only", endpoint=CUSTOM_ENDPOINT, transport=httpx.MockTransport(respond)
    )
    assert len(requests) == 1
    assert result.http_status == 502
    assert result.exception_class == "HTTPStatusError"
    assert "private response" not in repr(result)


def test_query_modes_preserve_bounds_and_output():
    current = build_diagnostic_query(BBOX, "current")
    fuel = build_diagnostic_query(BBOX, "fuel-only")
    assert current == build_overpass_query(BBOX)
    assert 'nwr["amenity"="fuel"](18.9,72.7,19.2,73.0);' in current
    assert 'nwr["amenity"="fuel"](18.9,72.7,19.2,73.0);' in fuel
    assert 'restaurant' in current and 'viewpoint' in current
    assert 'restaurant' not in fuel and 'viewpoint' not in fuel
    assert current.endswith("out center tags;") and fuel.endswith("out center tags;")
    with pytest.raises(ValueError):
        build_diagnostic_query(BBOX, "invalid")


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["current", "fuel-only"])
async def test_diagnostic_uses_first_segment_and_parses_fuel(mode):
    bbox = route_segment_bboxes(GEOMETRY)[0]
    requests = []

    def respond(request):
        requests.append(request)
        assert str(request.url) == OVERPASS_URL
        assert request.method == "POST"
        assert request.content.decode() == build_diagnostic_query(bbox, mode)
        assert request.headers["accept"] == "application/json"
        assert request.headers["user-agent"] == USER_AGENT
        assert request.extensions["timeout"]["read"] == OVERPASS_TIMEOUT_SECONDS
        return httpx.Response(200, json={"elements": [
            {"type": "node", "id": 1, "lat": 19, "lon": 72.9, "tags": {"amenity": "fuel"}},
            {"type": "way", "id": 2, "center": {"lat": 19, "lon": 72.9},
             "tags": {"amenity": "fuel"}},
            {"type": "node", "id": 3, "lat": 19, "lon": 72.9, "tags": {"amenity": "cafe"}},
        ]})

    result = await run_diagnostic(bbox, mode, transport=httpx.MockTransport(respond))
    assert len(requests) == 1
    assert result.http_status == 200
    assert result.returned_elements == 3
    assert result.parsed_fuel_stations == 2
    assert result.query_characters == len(requests[0].content.decode())
    assert result.headers_seconds is not None
    assert result.body_seconds is not None
    assert result.exception_class is None
    assert result.bbox_width_degrees == bbox[3] - bbox[1]
    assert result.bbox_height_degrees == bbox[2] - bbox[0]


@pytest.mark.asyncio
async def test_timeout_reports_class_without_message():
    def timeout(request):
        raise httpx.ReadTimeout("private detail", request=request)

    result = await run_diagnostic(BBOX, "fuel-only", transport=httpx.MockTransport(timeout))
    assert result.exception_class == "ReadTimeout"
    assert result.http_status is None
    assert result.returned_elements is None
    assert result.parsed_fuel_stations is None
    assert "private detail" not in repr(result)


@pytest.mark.asyncio
@pytest.mark.parametrize("response, expected", [
    (httpx.Response(502, text="private response"), "HTTPStatusError"),
    (httpx.Response(200, text="invalid private response"), "JSONDecodeError"),
    (httpx.Response(200, json={"unexpected": []}), "OverpassMalformedResponseError"),
])
async def test_http_and_malformed_response_failures(response, expected):
    result = await run_diagnostic(
        BBOX, "current", transport=httpx.MockTransport(lambda request: response)
    )
    assert result.http_status == response.status_code
    assert result.exception_class == expected
    assert result.returned_elements is None
    assert "private response" not in repr(result)


@pytest.mark.asyncio
async def test_body_timeout_preserves_received_status():
    class SlowBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            raise httpx.ReadTimeout("private detail")
            yield b""

    result = await run_diagnostic(
        BBOX, "current",
        transport=httpx.MockTransport(lambda request: httpx.Response(200, stream=SlowBody())),
    )
    assert result.http_status == 200
    assert result.exception_class == "ReadTimeout"
    assert result.headers_seconds is not None
    assert result.body_seconds is not None
