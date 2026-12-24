import pytest
from pyproj import Transformer
from shapely import segmentize, transform
from shapely.geometry import LineString, Point, Polygon, box
from shapely.geometry.base import BaseGeometry
from shapely.ops import unary_union

from app.geo import (
    _project_place_points,
    batch_route_progress_km,
    create_route_corridor,
    filter_places_near_route,
    geojson_to_linestring,
    project_geometry,
    route_progress_km,
    route_segment_bboxes,
)
from app.places import OSMPlace


def geographic_geometry(projected_coordinates):
    inverse = Transformer.from_crs("EPSG:32643", "EPSG:4326", always_xy=True)
    return {
        "type": "LineString",
        "coordinates": [list(inverse.transform(x, y)) for x, y in projected_coordinates],
    }


def bbox_polygon(bbox):
    south, west, north, east = bbox
    return box(west, south, east, north)


def test_segment_boxes_follow_distance_and_cover_full_corridor():
    # The vertices are deliberately unevenly spaced.
    geometry = geographic_geometry([
        (500_000, 2_100_000), (501_000, 2_100_000),
        (580_000, 2_100_000), (650_000, 2_100_000),
    ])
    boxes = route_segment_bboxes(geometry)
    assert len(boxes) == 3
    assert all(-90 <= s < n <= 90 and -180 <= w < e <= 180 for s, w, n, e in boxes)
    projected = project_geometry(geojson_to_linestring(geometry))
    inverse = Transformer.from_crs("EPSG:32643", "EPSG:4326", always_xy=True)
    full_corridor = transform(
        segmentize(create_route_corridor(projected), 100),
        inverse.transform, interleaved=False,
    )
    coverage = unary_union([bbox_polygon(bbox) for bbox in boxes])
    assert coverage.covers(full_corridor)
    for fraction in (0, 1 / 3, 2 / 3, 1):
        join = projected.interpolate(fraction, normalized=True)
        assert coverage.covers(Point(*inverse.transform(join.x, join.y)))
    # Joins are covered by both neighbouring boxes.
    assert bbox_polygon(boxes[0]).intersects(bbox_polygon(boxes[1]))
    assert bbox_polygon(boxes[1]).intersects(bbox_polygon(boxes[2]))


def test_segment_boxes_short_route_with_repeated_vertices():
    geometry = geographic_geometry([
        (500_000, 2_100_000), (500_000, 2_100_000), (510_000, 2_100_000),
    ])
    assert len(route_segment_bboxes(geometry)) == 1


def test_segment_boxes_long_route_use_metric_distance():
    geometry = geographic_geometry([(500_000, 2_100_000), (800_000, 2_100_000)])
    assert len(route_segment_bboxes(geometry)) == 5


def test_segment_boxes_cover_bent_route_and_join_buffers():
    geometry = geographic_geometry([
        (500_000, 2_100_000), (550_000, 2_100_000),
        (550_000, 2_150_000), (500_000, 2_150_000),
    ])
    projected = project_geometry(geojson_to_linestring(geometry))
    inverse = Transformer.from_crs("EPSG:32643", "EPSG:4326", always_xy=True)
    full_corridor = transform(
        segmentize(create_route_corridor(projected), 100),
        inverse.transform, interleaved=False,
    )
    boxes = route_segment_bboxes(geometry)
    assert len(boxes) == 3
    assert unary_union([bbox_polygon(bbox) for bbox in boxes]).covers(full_corridor)


@pytest.mark.parametrize("geometry", [
    None, {}, {"type": "Point", "coordinates": [72, 19]},
    {"type": "LineString", "coordinates": []},
    {"type": "LineString", "coordinates": [[72, 19], [72, 19]]},
    {"type": "LineString", "coordinates": [[72, 19], [float("nan"), 19]]},
    {"type": "LineString", "coordinates": [[179, 19], [-179, 19]]},
])
def test_segment_boxes_reject_invalid_routes(geometry):
    with pytest.raises(ValueError):
        route_segment_bboxes(geometry)


@pytest.mark.parametrize("value", [0, -1, True, "5000", float("inf"), float("nan")])
def test_segment_boxes_reject_invalid_sizes(value):
    geometry = {"type": "LineString", "coordinates": [[72.8, 19], [73, 19]]}
    with pytest.raises(ValueError):
        route_segment_bboxes(geometry, segment_length_m=value)
    with pytest.raises(ValueError):
        route_segment_bboxes(geometry, buffer_distance_m=value)


def make_place(
    stop_id: str,
    longitude: float,
    latitude: float,
    category: str = "fuel",
) -> OSMPlace:
    osm_type, osm_id = stop_id.split("/")
    return OSMPlace(
        stop_id=stop_id,
        osm_type=osm_type,
        osm_id=int(osm_id),
        name=None,
        category=category,
        latitude=latitude,
        longitude=longitude,
        tags={"amenity": "fuel"},
    )


def scalar_filter_reference(places, corridor):
    """Pre-optimization scalar path used as a correctness oracle."""
    retained = []
    for place in places:
        point = project_geometry(Point(place.longitude, place.latitude))
        if point.intersects(corridor):
            retained.append(place)
    return retained


def make_projected_route_and_station(progress_fraction: float, offset_m: float = 0):
    route = LineString([(300_000, 2_100_000), (300_000, 2_200_000)])
    projected_x = 300_000 + offset_m
    projected_y = 2_100_000 + progress_fraction * 100_000
    transformer = Transformer.from_crs("EPSG:32643", "EPSG:4326", always_xy=True)
    longitude, latitude = transformer.transform(projected_x, projected_y)
    return route, make_place("node/900", longitude, latitude)


def test_geojson_to_linestring_preserves_coordinates():
    coordinates = [[72.8, 19.1], [73.0, 19.0], [73.2, 18.9]]
    geometry = {"type": "LineString", "coordinates": coordinates}

    result = geojson_to_linestring(geometry)

    assert isinstance(result, LineString)
    assert list(result.coords) == [tuple(point) for point in coordinates]


@pytest.mark.parametrize(
    "geometry",
    [
        {"type": "Point", "coordinates": [72.8, 19.1]},
        {"coordinates": [[72.8, 19.1], [73.0, 19.0]]},
    ],
)
def test_geojson_to_linestring_rejects_wrong_geometry_type(geometry):
    with pytest.raises(ValueError, match="type must be 'LineString'"):
        geojson_to_linestring(geometry)


@pytest.mark.parametrize("coordinates", [[], None])
def test_geojson_to_linestring_rejects_empty_or_none_coordinates(coordinates):
    with pytest.raises(ValueError, match="coordinates must be a non-empty list"):
        geojson_to_linestring({"type": "LineString", "coordinates": coordinates})


def test_geojson_to_linestring_rejects_missing_coordinates():
    with pytest.raises(ValueError, match="include coordinates"):
        geojson_to_linestring({"type": "LineString"})


def test_project_geometry_returns_shapely_geometry():
    geometry = LineString([(72.8, 19.1), (73.8, 15.5)])

    projected = project_geometry(geometry)

    assert isinstance(projected, BaseGeometry)
    assert isinstance(projected, LineString)


def test_project_geometry_does_not_mutate_original():
    geometry = LineString([(72.8, 19.1), (73.8, 15.5)])
    original_coordinates = list(geometry.coords)

    project_geometry(geometry)

    assert list(geometry.coords) == original_coordinates


def test_project_geometry_coordinates_are_plausible_utm_metres_for_mumbai_goa():
    geometry = LineString([(72.8, 19.1), (73.8, 15.5)])

    projected = project_geometry(geometry)

    for easting, northing in projected.coords:
        assert 100_000 < easting < 500_000
        assert 1_500_000 < northing < 2_500_000


def test_create_route_corridor_uses_default_5000_metre_buffer():
    route = LineString([(0, 0), (10_000, 0)])

    corridor = create_route_corridor(route)

    assert isinstance(corridor, Polygon)
    min_x, min_y, max_x, max_y = corridor.bounds
    assert min_x == pytest.approx(-5_000)
    assert min_y == pytest.approx(-5_000)
    assert max_x == pytest.approx(15_000)
    assert max_y == pytest.approx(5_000)


def test_create_route_corridor_uses_custom_buffer_distance():
    route = LineString([(0, 0), (10_000, 0)])

    corridor = create_route_corridor(route, buffer_distance_m=2_000)

    assert isinstance(corridor, Polygon)
    assert corridor.bounds == pytest.approx((-2_000, -2_000, 12_000, 2_000))


def test_create_route_corridor_accepts_zero_buffer_distance():
    route = LineString([(0, 0), (10_000, 0)])

    corridor = create_route_corridor(route, buffer_distance_m=0)

    assert isinstance(corridor, Polygon)
    assert corridor.is_empty


def test_create_route_corridor_rejects_negative_buffer_distance():
    with pytest.raises(ValueError, match="non-negative"):
        create_route_corridor(LineString([(0, 0), (1, 1)]), buffer_distance_m=-1)


@pytest.mark.parametrize("buffer_distance", ["5000", True, False, None, float("nan"), float("inf")])
def test_create_route_corridor_rejects_invalid_buffer_distance_types(buffer_distance):
    with pytest.raises(ValueError, match="finite number"):
        create_route_corridor(LineString([(0, 0), (1, 1)]), buffer_distance_m=buffer_distance)


def test_filter_places_near_route_keeps_place_inside_corridor():
    place = make_place("node/101", 72.8777, 19.0760)
    projected_point = project_geometry(Point(place.longitude, place.latitude))
    corridor = projected_point.buffer(500)

    result = filter_places_near_route([place], corridor)

    assert len(result) == 1
    assert result[0] is place


def test_filter_places_near_route_excludes_place_outside_corridor():
    place = make_place("node/102", 73.2, 19.4)
    route_point = project_geometry(Point(72.8777, 19.0760))
    corridor = route_point.buffer(500)

    assert filter_places_near_route([place], corridor) == []


def test_filter_places_near_route_filters_multiple_places_in_input_order():
    inside_first = make_place("node/103", 72.8777, 19.0760)
    outside = make_place("node/104", 73.2, 19.4)
    inside_second = make_place("node/105", 72.8780, 19.0761)
    route_point = project_geometry(Point(72.8777, 19.0760))
    corridor = route_point.buffer(500)

    result = filter_places_near_route([inside_first, outside, inside_second], corridor)

    assert result == [inside_first, inside_second]
    assert result[0] is inside_first
    assert result[1] is inside_second


def test_filter_places_near_route_returns_empty_for_empty_input():
    assert filter_places_near_route([], Polygon()) == []


def test_filter_places_near_route_keeps_point_on_corridor_boundary():
    place = make_place("node/106", 72.8777, 19.0760)
    projected_point = project_geometry(Point(place.longitude, place.latitude))
    x, y = projected_point.x, projected_point.y
    corridor = box(x, y - 100, x + 100, y + 100)

    result = filter_places_near_route([place], corridor)

    assert len(result) == 1
    assert result[0] is place


def test_vectorized_filter_matches_scalar_for_inside_outside_boundary_and_categories():
    transformer = Transformer.from_crs("EPSG:4326", "EPSG:32643", always_xy=True)
    x, y = transformer.transform(72.8777, 19.0760)
    places = [
        make_place("node/201", 72.8777, 19.0760, "fuel"),
        make_place("node/202", 73.2, 19.4, "restaurant"),
        make_place("node/203", 72.8777, 19.0760, "cafe"),
        make_place("node/204", 72.8780, 19.0761, "viewpoint"),
    ]
    corridor = box(x, y, x + 100, y + 100)

    expected = scalar_filter_reference(places, corridor)
    actual = filter_places_near_route(places, corridor)

    assert actual == expected
    assert [place.stop_id for place in actual] == ["node/201", "node/203", "node/204"]
    assert all(actual_place is expected_place for actual_place, expected_place in zip(actual, expected))


def test_batch_projected_place_coordinates_match_scalar_pyproj_results():
    places = [
        make_place("node/211", 72.8777, 19.0760),
        make_place("node/212", 73.8278, 15.4909, "viewpoint"),
        make_place("node/213", 73.1, 18.0, "restaurant"),
    ]
    projected = _project_place_points(places)
    transformer = Transformer.from_crs("EPSG:4326", "EPSG:32643", always_xy=True)

    assert len(projected) == len(places)
    for place, projected_point in zip(places, projected):
        expected_x, expected_y = transformer.transform(place.longitude, place.latitude)
        assert projected_point.x == pytest.approx(expected_x, abs=1e-8)
        assert projected_point.y == pytest.approx(expected_y, abs=1e-8)


def test_batch_projection_supports_empty_input():
    assert len(_project_place_points([])) == 0
    assert filter_places_near_route([], Polygon()) == []


def test_route_progress_remains_equal_to_scalar_pyproj_projection():
    geometry = {
        "type": "LineString",
        "coordinates": [[72.8777, 19.0760], [73.8278, 15.4909]],
    }
    route = project_geometry(geojson_to_linestring(geometry))
    places = [
        make_place("node/221", 72.95, 18.8),
        make_place("node/222", 73.35, 17.3),
        make_place("node/223", 73.7, 15.9),
    ]
    transformer = Transformer.from_crs("EPSG:4326", "EPSG:32643", always_xy=True)

    for place in places:
        projected_x, projected_y = transformer.transform(place.longitude, place.latitude)
        expected = route.project(Point(projected_x, projected_y)) / 1000
        assert route_progress_km(route, place) == pytest.approx(expected, abs=1e-8)


def test_route_progress_is_zero_for_station_at_route_origin():
    route, station = make_projected_route_and_station(0)

    assert route_progress_km(route, station) == pytest.approx(0, abs=1e-8)


def test_route_progress_is_halfway_along_straight_route():
    route, station = make_projected_route_and_station(0.5)

    assert route_progress_km(route, station) == pytest.approx(50)


def test_route_progress_is_near_destination_for_station_near_route_end():
    route, station = make_projected_route_and_station(0.9)

    assert route_progress_km(route, station) == pytest.approx(90)


def test_route_progress_projects_station_away_from_route_to_nearest_position():
    route, station = make_projected_route_and_station(0.5, offset_m=10_000)

    assert route_progress_km(route, station) == pytest.approx(50)


@pytest.mark.parametrize(
    "longitude,latitude",
    [
        ("73.0", 19.0),
        (True, 19.0),
        (float("nan"), 19.0),
        (float("inf"), 19.0),
        (181, 19.0),
        (73.0, False),
        (73.0, float("nan")),
        (73.0, 91),
    ],
)
def test_route_progress_rejects_invalid_station_coordinates(longitude, latitude):
    route = LineString([(300_000, 2_100_000), (300_000, 2_200_000)])
    station = make_place("node/901", longitude, latitude)

    with pytest.raises(ValueError, match="station"):
        route_progress_km(route, station)


@pytest.mark.parametrize(
    "route",
    [None, Point(300_000, 2_100_000), LineString(), LineString([(1, 1), (1, 1)])],
)
def test_route_progress_rejects_invalid_route_geometry(route):
    station = make_place("node/902", 73.0, 19.0)

    with pytest.raises(ValueError, match="projected_route"):
        route_progress_km(route, station)


def test_route_progress_rejects_non_osmplace_station():
    route = LineString([(300_000, 2_100_000), (300_000, 2_200_000)])

    with pytest.raises(ValueError, match="OSMPlace"):
        route_progress_km(route, {"longitude": 73.0, "latitude": 19.0})


def test_batch_progress_matches_scalar_including_endpoints_and_duplicates():
    geometry = {"type": "LineString", "coordinates": [
        [72.88, 19.07], [73.1, 18.8], [73.83, 15.49],
    ]}
    places = [
        make_place("node/1", 72.88, 19.07),
        make_place("node/2", 73.83, 15.49),
        make_place("node/3", 73.1, 18.8),
        make_place("node/4", 73.1, 18.8),
        make_place("node/5", 73.4, 18.2),  # Off the route.
    ]
    route = project_geometry(geojson_to_linestring(geometry))
    expected = [route_progress_km(route, place) for place in places]
    actual = batch_route_progress_km(geometry, places)
    assert actual == pytest.approx(expected, abs=1e-8)
    assert actual[0] == pytest.approx(0, abs=1e-8)
    assert actual[1] == pytest.approx(route.length / 1000, abs=1e-8)
    assert actual[2] == actual[3]
    assert batch_route_progress_km(geometry, places[:1]) == pytest.approx(expected[:1])
    assert batch_route_progress_km({}, []) == []


@pytest.mark.parametrize("longitude,latitude", [
    ("73", 19), (True, 19), (73, False), (float("nan"), 19),
    (73, float("inf")), (181, 19), (73, -91), (10**500, 19),
])
def test_batch_progress_rejects_invalid_places(longitude, latitude):
    geometry = {"type": "LineString", "coordinates": [[72.88, 19.07], [73.1, 18.8]]}
    with pytest.raises(ValueError, match="station"):
        batch_route_progress_km(geometry, [make_place("node/1", longitude, latitude)])


def test_batch_progress_rejects_invalid_route_and_place_type():
    place = make_place("node/1", 73, 19)
    with pytest.raises(ValueError):
        batch_route_progress_km({"type": "Point", "coordinates": [73, 19]}, [place])
    with pytest.raises(ValueError):
        batch_route_progress_km({"type": "LineString", "coordinates": [[73, 19], [73, 19]]}, [place])
    with pytest.raises(ValueError, match="OSMPlace"):
        batch_route_progress_km({}, [{}])
