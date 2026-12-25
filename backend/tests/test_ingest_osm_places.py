"""Local tests for the standalone ingestion experiment; no PBF download needed."""

import json
import logging
from types import SimpleNamespace
import sys

import pytest
from shapely.geometry import box, mapping

from scripts import ingest_osm_places as ingest


ROUTE = {"type": "LineString", "coordinates": [[72.88, 19.07], [72.90, 19.08]]}


@pytest.mark.parametrize(("kind", "tags", "category"), [
    ("node", {"amenity": "fuel"}, "fuel"),
    ("way", {"amenity": "restaurant", "name": "Cafe Road"}, "restaurant"),
    ("relation", {"amenity": "cafe"}, "cafe"),
    ("node", {"tourism": "viewpoint"}, "viewpoint"),
    ("node", {"tourism": "attraction", "historic": "castle"}, "historical_attraction"),
    ("way", {"tourism": "attraction", "natural": "peak"}, "natural_attraction"),
    ("relation", {"tourism": "attraction", "name": "Visitor site"}, "tourist_attraction"),
])
def test_normalization_preserves_identity_category_and_tags(kind, tags, category):
    bounds = (72.8, 19.0, 72.9, 19.2)
    feature = ingest.Feature(kind, 123, tags, bounds, (("node", 9),))
    places, duplicates, invalid = ingest.normalize_features([feature], {("node", 9): bounds})
    assert (duplicates, invalid) == (0, 0)
    place = places[0]
    assert place.stop_id == f"{kind}/123"
    assert (place.osm_type, place.osm_id, place.category) == (kind, 123, category)
    assert place.tags == tags
    assert place.name == tags.get("name")
    assert (place.longitude, place.latitude) == pytest.approx((72.85, 19.1))


def test_deduplication_is_by_type_and_id_and_missing_geometry_is_reported():
    bounds = (72.8, 19.0, 72.8, 19.0)
    node = ingest.Feature("node", 1, {"amenity": "fuel"}, bounds)
    way = ingest.Feature("way", 1, {"amenity": "fuel"}, bounds)
    missing = ingest.Feature("relation", 2, {"amenity": "fuel"}, members=(("way", 99),))
    places, duplicates, invalid = ingest.normalize_features([node, node, way, missing], {})
    assert [p.stop_id for p in places] == ["node/1", "way/1"]
    assert all(p.name is None for p in places)
    assert (duplicates, invalid) == (1, 1)
    assert ingest.merge_bounds([bounds, None]) is None
    assert ingest.merge_bounds([]) is None


def test_bounds_are_full_geometry_extent_not_average_of_member_centres():
    bounds = ingest.merge_bounds([(72, 19, 72, 19), (74, 21, 74, 21)])
    assert bounds == (72, 19, 74, 21)
    feature = ingest.Feature("relation", 7, {"amenity": "fuel"}, members=(("node", 1), ("way", 2)))
    places, _, invalid = ingest.normalize_features([feature], {
        ("node", 1): (72, 19, 72, 19), ("way", 2): (73, 20, 74, 21),
    })
    assert invalid == 0
    assert (places[0].longitude, places[0].latitude) == (73, 20)


def test_invalid_locations_and_unsupported_tags():
    assert ingest.location_bounds(SimpleNamespace(valid=lambda: False)) is None
    assert ingest.location_bounds(SimpleNamespace(valid=lambda: True, lon=float("nan"), lat=19)) is None
    assert ingest.location_bounds(SimpleNamespace(valid=lambda: True, lon=72, lat=91)) is None
    assert not ingest.is_target({"amenity": "school"})
    assert ingest.is_target({"tourism": "viewpoint"})
    assert ingest.is_target({"tourism": "attraction", "historic": "castle"})
    assert ingest.is_target({"tourism": "attraction", "natural": "peak"})
    assert ingest.is_target({"tourism": "attraction"})
    assert not ingest.is_target({"historic": "castle"})
    assert not ingest.is_target({"natural": "peak"})


def test_coverage_uses_boundary_not_just_header_rectangle():
    corridor = ingest.route_corridor(ROUTE)
    bounds = (72, 18, 74, 20)
    assert ingest.coverage_result(corridor, bounds)["status"] == "unknown_without_boundary"
    assert ingest.coverage_result(corridor, (72, 18, 72.89, 20))["status"] == "outside_declared_bounds"
    assert ingest.coverage_result(corridor, bounds, mapping(box(*bounds)))["status"] == "covers"
    assert ingest.coverage_result(corridor, bounds, mapping(box(72, 18, 72.89, 20)))["status"] == "does_not_cover"
    with pytest.raises(ValueError, match="boundary"):
        ingest.coverage_result(corridor, bounds, ROUTE)


def test_ingest_writes_jsonl_reports_corridor_and_logs_stages(tmp_path, monkeypatch, caplog):
    route = tmp_path / "route.json"
    route.write_text(json.dumps({"geometry": ROUTE}), encoding="utf-8")
    output = tmp_path / "places.jsonl"
    features = [
        ingest.Feature("node", 1, {"amenity": "fuel"}, (72.89, 19.075, 72.89, 19.075)),
        ingest.Feature("way", 2, {"amenity": "cafe"}, (73.9, 19, 73.9, 19)),
        ingest.Feature("node", 3, {"amenity": "fuel"}),
    ]
    monkeypatch.setattr(ingest, "read_pbf", lambda _: (ingest.normalize_features(features, {}), (72, 18, 74, 20)))
    with caplog.at_level(logging.INFO, logger=ingest.__name__):
        report = ingest.ingest(tmp_path / "example.pbf", route, output)
    records = [json.loads(line) for line in output.read_text(encoding="utf-8").splitlines()]
    assert [r["stop_id"] for r in records] == ["node/1", "way/2"]
    assert records[0]["name"] is None
    assert report["total_records"] == 2
    assert report["by_category"] == {
        "fuel": 1, "restaurant": 0, "cafe": 1, "viewpoint": 0,
        "historical_attraction": 0, "natural_attraction": 0, "tourist_attraction": 0,
    }
    assert report["by_osm_type"] == {"node": 1, "way": 1, "relation": 0}
    assert report["missing_names"] == 2
    assert report["invalid_or_missing_coordinates_or_geometry"] == 1
    assert report["within_route_corridor"] == 1
    assert report["output_bytes"] == output.stat().st_size
    assert "stage=prepare_route_and_boundary duration_seconds=" in caplog.text
    assert "stage=write_jsonl duration_seconds=" in caplog.text
    with pytest.raises(FileExistsError):
        ingest.ingest(tmp_path / "example.pbf", route, output)
    with pytest.raises(ValueError, match="differ"):
        ingest.ingest(tmp_path / "example.pbf", route, route)


def test_reader_resolves_relation_members_with_mock_osmium(tmp_path, monkeypatch, caplog):
    def loc(lon, lat):
        return SimpleNamespace(valid=lambda: True, lon=lon, lat=lat)

    def tag(k, v):
        return SimpleNamespace(k=k, v=v)

    nodes = [SimpleNamespace(id=1, tags=[tag("amenity", "fuel")], location=loc(72, 19)),
             SimpleNamespace(id=2, tags=[], location=loc(74, 21))]
    ways = [SimpleNamespace(id=3, tags=[tag("amenity", "cafe")],
                            nodes=[SimpleNamespace(location=loc(72, 19)), SimpleNamespace(location=loc(73, 20))])]
    relations = [SimpleNamespace(id=4, tags=[tag("tourism", "viewpoint")],
                                 members=[SimpleNamespace(type="w", ref=3), SimpleNamespace(type="n", ref=2)]),
                 SimpleNamespace(id=5, tags=[tag("amenity", "fuel")],
                                 members=[SimpleNamespace(type="r", ref=99)]),
                 SimpleNamespace(id=6, tags=[tag("amenity", "fuel")],
                                 members=[SimpleNamespace(type="r", ref=7)]),
                 SimpleNamespace(id=7, tags=[], members=[SimpleNamespace(type="n", ref=2)]),
                 SimpleNamespace(id=8, tags=[tag("amenity", "fuel")],
                                 members=[SimpleNamespace(type="r", ref=8)])]

    class Handler:
        pass

    class Locations:
        def __init__(self, table):
            self.ignored = False

        def ignore_errors(self):
            self.ignored = True

    def apply(path, locations, handler):
        assert locations.ignored
        for kind, objects in (("node", nodes), ("way", ways), ("relation", relations)):
            callback = getattr(handler, kind, None)
            if callback:
                for obj in objects:
                    callback(obj)

    class Reader:
        def __init__(self, path):
            pass

        def header(self):
            bounds = SimpleNamespace(valid=lambda: True, bottom_left=loc(70, 18), top_right=loc(75, 22))
            return SimpleNamespace(box=lambda: bounds)

        def close(self):
            pass

    monkeypatch.setitem(sys.modules, "osmium", SimpleNamespace(
        SimpleHandler=Handler, io=SimpleNamespace(Reader=Reader),
        index=SimpleNamespace(create_map=lambda kind: {}), NodeLocationsForWays=Locations, apply=apply,
    ))
    with caplog.at_level(logging.INFO, logger=ingest.__name__):
        (places, duplicates, invalid), bounds = ingest.read_pbf(tmp_path / "local.pbf")
    assert bounds == (70, 18, 75, 22)
    assert [p.stop_id for p in places] == ["node/1", "way/3", "relation/4", "relation/6"]
    assert (places[2].longitude, places[2].latitude) == (73, 20)
    assert (places[3].longitude, places[3].latitude) == (74, 21)
    assert (duplicates, invalid) == (0, 2)
    assert "stage=target_scan_complete duration_seconds=" in caplog.text
    assert "target_relations=4" in caplog.text
    assert "stage=relation_member_scan_complete" in caplog.text
    assert "stage=normalize_features duration_seconds=" in caplog.text


def test_read_pbf_with_real_osmium(tmp_path):
    osmium = pytest.importorskip("osmium", reason="Optional ingestion dependency")
    path = tmp_path / "places.osm.pbf"
    mutable = osmium.osm.mutable
    writer = osmium.SimpleWriter(str(path))
    try:
        # OSM files are ordered by object type and then ID.
        writer.add_node(mutable.Node(id=1, location=(72.88, 19.07), tags={"amenity": "fuel"}))
        writer.add_node(mutable.Node(id=2, location=(72.90, 19.10)))
        writer.add_node(mutable.Node(id=3, location=(72.92, 19.12)))
        writer.add_node(mutable.Node(id=4, location=(72.94, 19.11)))
        writer.add_way(mutable.Way(id=10, nodes=[2, 3, 4], tags={"amenity": "restaurant", "name": "Test Restaurant"}))
        # Node 999 is deliberately absent from the file.
        writer.add_way(mutable.Way(id=11, nodes=[2, 999], tags={"amenity": "fuel"}))
        writer.add_relation(mutable.Relation(
            id=20, members=[("w", 10, ""), ("n", 1, "")], tags={"tourism": "viewpoint"},
        ))
        writer.add_relation(mutable.Relation(
            id=21, members=[("w", 11, ""), ("n", 999, "")], tags={"amenity": "fuel"},
        ))
    finally:
        writer.close()

    # Check the real location handler separately from the normalized output.
    way_locations = {}

    class InspectWays(osmium.SimpleHandler):
        def way(self, way):
            way_locations[way.id] = [
                (node.location.lon, node.location.lat) if node.location.valid() else None
                for node in way.nodes
            ]

    ingest.apply_with_locations(osmium, path, InspectWays())
    assert way_locations[10] == [(72.90, 19.10), (72.92, 19.12), (72.94, 19.11)]
    assert way_locations[11] == [(72.90, 19.10), None]

    (places, duplicates, invalid), _ = ingest.read_pbf(path)
    by_id = {place.stop_id: place for place in places}
    assert set(by_id) == {"node/1", "way/10", "relation/20"}
    assert (by_id["node/1"].longitude, by_id["node/1"].latitude) == pytest.approx((72.88, 19.07))
    assert by_id["node/1"].category == "fuel"
    assert by_id["node/1"].name is None
    assert (by_id["way/10"].longitude, by_id["way/10"].latitude) == pytest.approx((72.92, 19.11))
    assert by_id["way/10"].category == "restaurant"
    assert by_id["way/10"].name == "Test Restaurant"
    # The relation centre includes the fuel node and all restaurant way nodes.
    assert (by_id["relation/20"].longitude, by_id["relation/20"].latitude) == pytest.approx((72.91, 19.095))
    assert by_id["relation/20"].category == "viewpoint"
    assert (duplicates, invalid) == (0, 2)
