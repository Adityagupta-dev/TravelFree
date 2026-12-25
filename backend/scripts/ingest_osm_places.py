"""Build an inspectable OSM place JSONL from a local PBF. No network access.

Run from backend with python -m scripts.ingest_osm_places --help.
PyOsmium is an optional, ingestion-only dependency.
"""

import argparse
from collections import Counter
from dataclasses import asdict, dataclass
import json
import logging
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
from app.places import OSMPlace, classify_osm_category, parse_osm_element, route_bbox

Bounds = tuple[float, float, float, float]  # west, south, east, north
Key = tuple[str, int]
KINDS = {"n": "node", "w": "way", "r": "relation"}
CATEGORIES = (
    "fuel", "restaurant", "cafe", "viewpoint", "historical_attraction",
    "natural_attraction", "tourist_attraction",
)
MAX_REFERENCE_PASSES = 8
PROGRESS_INTERVAL = 1_000_000
logger = logging.getLogger(__name__)


def _log_stage(stage: str, started: float, **counts) -> None:
    details = " ".join(f"{key}={value}" for key, value in counts.items())
    logger.info(
        "ingest stage=%s duration_seconds=%.3f%s",
        stage,
        perf_counter() - started,
        f" {details}" if details else "",
    )


@dataclass
class Feature:
    """A copied OSM record. PyOsmium objects cannot outlive their callbacks."""

    kind: str
    id: int
    tags: dict[str, str]
    bounds: Bounds | None = None
    members: tuple[Key, ...] = ()


def is_target(tags: dict[str, str]) -> bool:
    return classify_osm_category(tags) is not None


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

    objects_by_kind: Counter[str] = Counter()
    targets_by_kind: Counter[str] = Counter()
    processed_objects = [0]

    def handle_target(kind: str, obj) -> dict[str, str] | None:
        processed_objects[0] += 1
        objects_by_kind[kind] += 1
        if processed_objects[0] % PROGRESS_INTERVAL == 0:
            logger.info(
                "ingest scan_progress stage=target_scan objects=%d nodes=%d ways=%d relations=%d",
                processed_objects[0], objects_by_kind["node"],
                objects_by_kind["way"], objects_by_kind["relation"],
            )
        tags = {tag.k: tag.v for tag in obj.tags}
        if is_target(tags):
            targets_by_kind[kind] += 1
            return tags
        return None

    class TargetReader(osmium.SimpleHandler):
        def node(self, obj):
            tags = handle_target("node", obj)
            if tags is not None:
                features.append(Feature("node", obj.id, tags, location_bounds(obj.location)))

        def way(self, obj):
            tags = handle_target("way", obj)
            if tags is not None:
                bounds = merge_bounds([location_bounds(node.location) for node in obj.nodes])
                features.append(Feature("way", obj.id, tags, bounds))

        def relation(self, obj):
            tags = handle_target("relation", obj)
            if tags is not None:
                members = tuple((KINDS.get(m.type, "unknown"), m.ref) for m in obj.members)
                features.append(Feature("relation", obj.id, tags, members=members))

    stage_started = perf_counter()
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
    _log_stage("read_pbf_header", stage_started)

    stage_started = perf_counter()
    logger.info("ingest stage_start=target_scan_with_way_location_index")
    apply_with_locations(osmium, path, TargetReader())
    _log_stage(
        "target_scan_complete",
        stage_started,
        objects=processed_objects[0],
        nodes=objects_by_kind["node"],
        ways=objects_by_kind["way"],
        relations=objects_by_kind["relation"],
        targets=sum(targets_by_kind.values()),
        target_nodes=targets_by_kind["node"],
        target_ways=targets_by_kind["way"],
        target_relations=targets_by_kind["relation"],
    )
    needed = {member for feature in features if feature.kind == "relation" for member in feature.members}
    bounds_by_member: dict[Key, Bounds | None] = {}
    relation_members: dict[Key, tuple[Key, ...]] = {}

    for pass_number in range(1, MAX_REFERENCE_PASSES + 1):
        if not needed:
            break
        stage_started = perf_counter()
        needed_before = len(needed)
        found: set[Key] = set()
        pass_objects: Counter[str] = Counter()

        class MemberReader(osmium.SimpleHandler):
            def node(self, obj):
                pass_objects["node"] += 1
                key = ("node", obj.id)
                if key in needed:
                    found.add(key)
                    bounds_by_member[key] = location_bounds(obj.location)

            def way(self, obj):
                pass_objects["way"] += 1
                key = ("way", obj.id)
                if key in needed:
                    found.add(key)
                    bounds_by_member[key] = merge_bounds([location_bounds(n.location) for n in obj.nodes])

            def relation(self, obj):
                pass_objects["relation"] += 1
                key = ("relation", obj.id)
                if key in needed:
                    found.add(key)
                    relation_members[key] = tuple(
                        (KINDS.get(m.type, "unknown"), m.ref) for m in obj.members
                    )

        logger.info(
            "ingest stage_start=relation_member_scan pass=%d needed=%d",
            pass_number, needed_before,
        )
        apply_with_locations(osmium, path, MemberReader())
        discovered = {child for key in found for child in relation_members.get(key, ())}
        needed = discovered - set(bounds_by_member) - set(relation_members) - found
        _log_stage(
            "relation_member_scan_complete",
            stage_started,
            pass_number=pass_number,
            objects=sum(pass_objects.values()),
            nodes=pass_objects["node"],
            ways=pass_objects["way"],
            relations=pass_objects["relation"],
            needed_before=needed_before,
            found=len(found),
            discovered=len(discovered),
            needed_after=len(needed),
        )

    stage_started = perf_counter()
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
    _log_stage(
        "resolve_relation_bounds",
        stage_started,
        target_relations=sum(feature.kind == "relation" for feature in features),
        resolved_members=len(bounds_by_member),
        unresolved_members=sum(bounds is None for bounds in bounds_by_member.values()),
    )

    stage_started = perf_counter()
    normalized = normalize_features(features, bounds_by_member)
    places, duplicates, invalid = normalized
    _log_stage(
        "normalize_features",
        stage_started,
        target_features=len(features),
        places=len(places),
        duplicates=duplicates,
        invalid=invalid,
    )
    return normalized, declared_bounds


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
    stage_started = perf_counter()
    corridor = route_corridor(read_geojson(route_file))
    boundary = read_geojson(boundary_file) if boundary_file else None
    boundary_bounds = extract_bounds_from_boundary(boundary) if boundary is not None else None
    _log_stage("prepare_route_and_boundary", stage_started)
    stage_started = perf_counter()
    (places, duplicates, invalid), declared_bounds = read_pbf(pbf)
    _log_stage("read_and_normalize_pbf", stage_started,
               targets=len(places) + duplicates + invalid,
               places=len(places), duplicates=duplicates, invalid=invalid)
    stage_started = perf_counter()
    coverage = coverage_result(corridor, declared_bounds, boundary)
    _log_stage("check_extract_coverage", stage_started, status=coverage["status"])
    stage_started = perf_counter()
    nearby_ids = {p.stop_id for p in filter_places_near_route(places, corridor)}
    _log_stage("filter_places_to_route_corridor", stage_started,
               input_places=len(places), retained=len(nearby_ids))
    # Exclusive creation prevents overwriting an existing dataset by accident.
    stage_started = perf_counter()
    with output.open("x", encoding="utf-8", newline="\n") as stream:
        for place in places:
            stream.write(json.dumps(asdict(place), ensure_ascii=False, allow_nan=False) + "\n")
    _log_stage("write_jsonl", stage_started,
               records=len(places), output_bytes=output.stat().st_size)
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
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        report = ingest(args.pbf, args.route_geometry, args.output, args.extract_boundary)
    except (OSError, ValueError, RuntimeError) as exc:
        parser.exit(1, f"Ingestion failed: {exc}\n")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
