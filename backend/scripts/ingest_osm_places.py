"""Build an inspectable OSM place JSONL from a local PBF. No network access.

Run from backend with python -m scripts.ingest_osm_places --help.
PyOsmium is an optional, ingestion-only dependency.
"""

import argparse
from collections import Counter
from dataclasses import asdict, dataclass
import json
import math
from pathlib import Path
from time import perf_counter

from shapely import segmentize
from shapely.geometry import box, shape

from app.local_places import validate_extract_bounds
from app.geo import (
    create_route_corridor,
    filter_places_near_route,
    geojson_to_linestring,
    project_geometry,
)
from app.places import OSMPlace, parse_osm_element, route_bbox

Bounds = tuple[float, float, float, float]  # west, south, east, north
Key = tuple[str, int]
KINDS = {"n": "node", "w": "way", "r": "relation"}
CATEGORIES = ("fuel", "restaurant", "cafe", "viewpoint")
MAX_REFERENCE_PASSES = 8


@dataclass
class Feature:
    """A copied OSM record. PyOsmium objects cannot outlive their callbacks."""

    kind: str
    id: int
    tags: dict[str, str]
    bounds: Bounds | None = None
    members: tuple[Key, ...] = ()


def is_target(tags: dict[str, str]) -> bool:
    return tags.get("amenity") in {"fuel", "restaurant", "cafe"} or tags.get("tourism") == "viewpoint"


def merge_bounds(bounds: list[Bounds | None]) -> Bounds | None:
    """Do not return a partial bounding box when any member is missing."""
    if not bounds or any(bound is None for bound in bounds):
        return None
    return (min(b[0] for b in bounds), min(b[1] for b in bounds),
            max(b[2] for b in bounds), max(b[3] for b in bounds))


def location_bounds(location) -> Bounds | None:
    if not location.valid():
        return None
    lon, lat = location.lon, location.lat
    if not (math.isfinite(lon) and math.isfinite(lat) and -180 <= lon <= 180 and -90 <= lat <= 90):
        return None
    return lon, lat, lon, lat


def feature_to_place(feature: Feature, bounds: Bounds | None) -> OSMPlace | None:
    if bounds is None:
        return None
    west, south, east, north = bounds
    lat, lon = (south + north) / 2, (west + east) / 2
    element = {"type": feature.kind, "id": feature.id, "tags": feature.tags}
    if feature.kind == "node":
        element.update(lat=lat, lon=lon)
    else:
        element["center"] = {"lat": lat, "lon": lon}
    return parse_osm_element(element)


def normalize_features(features: list[Feature], member_bounds: dict[Key, Bounds | None]):
    """Normalize copied features, deduplicating by OSM type and ID."""
    places = []
    seen = set()
    duplicates = invalid = 0
    for feature in features:
        key = (feature.kind, feature.id)
        if key in seen:
            duplicates += 1
            continue
        seen.add(key)
        bounds = feature.bounds
        if feature.kind == "relation":
            bounds = merge_bounds([member_bounds.get(member) for member in feature.members])
        place = feature_to_place(feature, bounds)
        if place is None:
            invalid += 1
        else:
            places.append(place)
    return places, duplicates, invalid


def apply_with_locations(osmium, path, handler):
    """Keep scanning when an extract omits a referenced node."""
    locations = osmium.index.create_map("flex_mem")
    node_locations = osmium.NodeLocationsForWays(locations)
    node_locations.ignore_errors()
    # Close the reader explicitly. Passing a filename directly to apply can
    # leave its internal reader alive until interpreter shutdown on Windows.
    reader = osmium.io.Reader(str(path))
    try:
        osmium.apply(reader, node_locations, handler)
    finally:
        reader.close()


def read_pbf(path: Path):
    """Read targets, then resolve the members of target relations.

    Nested relations are resolved with bounded additional scans. Missing, cyclic
    or too-deep references are reported as incomplete instead of using a partial centre.
    Location indexing may require substantial memory for large extracts.
    """
    try:
        import osmium
    except ImportError as exc:
        raise RuntimeError("Install the ingestion-only dependency with pip install osmium") from exc

    features: list[Feature] = []

    class TargetReader(osmium.SimpleHandler):
        def node(self, obj):
            tags = {tag.k: tag.v for tag in obj.tags}
            if is_target(tags):
                features.append(Feature("node", obj.id, tags, location_bounds(obj.location)))

        def way(self, obj):
            tags = {tag.k: tag.v for tag in obj.tags}
            if is_target(tags):
                bounds = merge_bounds([location_bounds(node.location) for node in obj.nodes])
                features.append(Feature("way", obj.id, tags, bounds))

        def relation(self, obj):
            tags = {tag.k: tag.v for tag in obj.tags}
            if is_target(tags):
                members = tuple((KINDS.get(m.type, "unknown"), m.ref) for m in obj.members)
                features.append(Feature("relation", obj.id, tags, members=members))

    reader = osmium.io.Reader(str(path))
    try:
        header_box = reader.header().box()
        declared_bounds = None
        if header_box.valid():
            declared_bounds = merge_bounds([
                location_bounds(header_box.bottom_left), location_bounds(header_box.top_right)
            ])
    finally:
        reader.close()

    apply_with_locations(osmium, path, TargetReader())
    needed = {member for feature in features if feature.kind == "relation" for member in feature.members}
    bounds_by_member: dict[Key, Bounds | None] = {}
    relation_members: dict[Key, tuple[Key, ...]] = {}

    for _ in range(MAX_REFERENCE_PASSES):
        if not needed:
            break
        found: set[Key] = set()

        class MemberReader(osmium.SimpleHandler):
            def node(self, obj):
                key = ("node", obj.id)
                if key in needed:
                    found.add(key)
                    bounds_by_member[key] = location_bounds(obj.location)

            def way(self, obj):
                key = ("way", obj.id)
                if key in needed:
                    found.add(key)
                    bounds_by_member[key] = merge_bounds([location_bounds(n.location) for n in obj.nodes])

            def relation(self, obj):
                key = ("relation", obj.id)
                if key in needed:
                    found.add(key)
                    relation_members[key] = tuple(
                        (KINDS.get(m.type, "unknown"), m.ref) for m in obj.members
                    )

        apply_with_locations(osmium, path, MemberReader())
        discovered = {child for key in found for child in relation_members.get(key, ())}
        needed = discovered - set(bounds_by_member) - set(relation_members) - found

    def resolve(key: Key, visiting: set[Key], depth: int = 0) -> Bounds | None:
        if key in bounds_by_member:
            return bounds_by_member[key]
        if key in visiting or depth >= MAX_REFERENCE_PASSES:
            return None
        members = relation_members.get(key)
        if members is None:
            return None
        visiting.add(key)
        bounds = merge_bounds([resolve(member, visiting, depth + 1) for member in members])
        visiting.remove(key)
        bounds_by_member[key] = bounds
        return bounds

    for feature in features:
        if feature.kind == "relation":
            for member in feature.members:
                resolve(member, set())

    return normalize_features(features, bounds_by_member), declared_bounds


def read_geojson(path: Path):
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError("GeoJSON must be an object")
    return data.get("geometry", data)


def route_corridor(route_geometry: dict):
    route_bbox(route_geometry, padding_degrees=0)
    projected = project_geometry(geojson_to_linestring(route_geometry))
    if projected.is_empty or not projected.is_valid or not math.isfinite(projected.length) or projected.length <= 0:
        raise ValueError("Route must have a positive finite projected length")
    return create_route_corridor(projected, 5000)


def extract_bounds_from_boundary(boundary) -> Bounds:
    """Read the WGS84 envelope of the supplied extract polygon."""
    polygon = shape(boundary)
    if polygon.geom_type not in {"Polygon", "MultiPolygon"} or polygon.is_empty or not polygon.is_valid:
        raise ValueError("Extract boundary must be a valid non-empty GeoJSON polygon")
    bounds = validate_extract_bounds(polygon.bounds)
    if bounds[2] - bounds[0] > 180:
        raise ValueError("Antimeridian-crossing extract bounds are not supported")
    return bounds


def coverage_result(corridor, declared_bounds: Bounds | None, boundary=None) -> dict:
    """Check a supplied extract polygon, or provide only a header-bounds indication."""
    def covers(geometry):
        # Densify geographic edges before projection to reduce curvature error.
        return bool(project_geometry(segmentize(geometry, 0.01)).covers(corridor))

    header_covers = covers(box(*declared_bounds)) if declared_bounds else None
    if boundary is None:
        status = "outside_declared_bounds" if header_covers is False else "unknown_without_boundary"
        return {"status": status, "declared_bounds_cover_corridor": header_covers}
    extract_bounds_from_boundary(boundary)
    polygon = shape(boundary)
    return {"status": "covers" if covers(polygon) else "does_not_cover",
            "declared_bounds_cover_corridor": header_covers}


def ingest(pbf: Path, route_file: Path, output: Path, boundary_file: Path | None = None) -> dict:
    started = perf_counter()
    if output.resolve() in {p.resolve() for p in (pbf, route_file, boundary_file) if p is not None}:
        raise ValueError("Output must differ from input files")
    corridor = route_corridor(read_geojson(route_file))
    boundary = read_geojson(boundary_file) if boundary_file else None
    boundary_bounds = extract_bounds_from_boundary(boundary) if boundary is not None else None
    (places, duplicates, invalid), declared_bounds = read_pbf(pbf)
    coverage = coverage_result(corridor, declared_bounds, boundary)
    nearby_ids = {p.stop_id for p in filter_places_near_route(places, corridor)}
    # Exclusive creation prevents overwriting an existing dataset by accident.
    with output.open("x", encoding="utf-8", newline="\n") as stream:
        for place in places:
            stream.write(json.dumps(asdict(place), ensure_ascii=False, allow_nan=False) + "\n")
    categories = Counter(p.category for p in places)
    types = Counter(p.osm_type for p in places)
    return {
        "total_records": len(places),
        "by_category": {key: categories[key] for key in CATEGORIES},
        "by_osm_type": {key: types[key] for key in KINDS.values()},
        "missing_names": sum(p.name is None for p in places),
        "invalid_or_missing_coordinates_or_geometry": invalid,
        "duplicate_records": duplicates,
        "within_route_corridor": len(nearby_ids),
        "coverage": coverage,
        "declared_bounds_west_south_east_north": declared_bounds,
        "extract_boundary_bounds_west_south_east_north": boundary_bounds,
        "output_bytes": output.stat().st_size,
        "duration_seconds": perf_counter() - started,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pbf", type=Path, required=True, help="Local OSM PBF extract")
    parser.add_argument("--route-geometry", type=Path, required=True, help="Saved Mumbai–Panaji GeoJSON or route JSON")
    parser.add_argument("--output", type=Path, required=True, help="New JSONL file (must not exist)")
    parser.add_argument("--extract-boundary", type=Path, help="Matching extract boundary as GeoJSON Polygon/MultiPolygon")
    args = parser.parse_args()
    try:
        report = ingest(args.pbf, args.route_geometry, args.output, args.extract_boundary)
    except (OSError, ValueError, RuntimeError) as exc:
        parser.exit(1, f"Ingestion failed: {exc}\n")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
