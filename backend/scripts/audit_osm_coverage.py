"""Audit a local ingestion JSONL against a saved route. Writes JSON to stdout."""

import argparse
from collections import Counter, defaultdict
import json
import math
from pathlib import Path

from shapely import line_locate_point, points
from shapely.geometry import Point

from app.geo import (
    create_route_corridor,
    filter_places_near_route,
    geojson_to_linestring,
    project_geometry,
)
from app.places import OSMPlace, parse_osm_element, route_bbox

CATEGORIES = (
    "fuel", "restaurant", "cafe", "viewpoint", "historical_attraction",
    "natural_attraction", "tourist_attraction",
)
SECTION_COUNT = 10
WARNING = (
    "Mapped records do not establish real-world completeness or current operating "
    "status. Verify fuel availability before travelling."
)


def read_places(path: Path) -> list[OSMPlace]:
    """Read normalized ingestion records, rejecting malformed or repeated IDs."""
    places = []
    seen = set()
    with path.open(encoding="utf-8-sig") as stream:
        for line_number, line in enumerate(stream, 1):
            if not line.strip():
                continue
            try:
                record = json.loads(line)
                if not isinstance(record, dict):
                    raise ValueError("record must be an object")
                element = {
                    "type": record.get("osm_type"),
                    "id": record.get("osm_id"),
                    "tags": record.get("tags"),
                    "lat": record.get("latitude"),
                    "lon": record.get("longitude"),
                    "center": {"lat": record.get("latitude"), "lon": record.get("longitude")},
                }
                place = parse_osm_element(element)
                if (place is None or place.stop_id != record.get("stop_id")
                        or place.category != record.get("category")
                        or place.name != record.get("name")):
                    raise ValueError("invalid or inconsistent place fields")
                if place.stop_id in seen:
                    raise ValueError("duplicate OSM identity")
            except (ValueError, TypeError) as exc:
                raise ValueError(f"Invalid JSONL record at line {line_number}: {exc}") from exc
            seen.add(place.stop_id)
            places.append(place)
    return places


def section_for_progress(progress_m: float, route_length_m: float, count: int = SECTION_COUNT) -> int:
    """Return a one-based section, assigning the final endpoint to the last."""
    if (isinstance(count, bool) or not isinstance(count, int) or count <= 0
            or not math.isfinite(route_length_m) or route_length_m <= 0
            or not math.isfinite(progress_m) or not 0 <= progress_m <= route_length_m):
        raise ValueError("Invalid route progress, length or section count")
    return min(count, int(progress_m / route_length_m * count) + 1)


def category_counts(places: list[OSMPlace]) -> dict[str, int]:
    counts = Counter(place.category for place in places)
    return {category: counts[category] for category in CATEGORIES}


def close_fuel_pairs(
    places: list[OSMPlace], xy: dict[str, tuple[float, float]], threshold_m: float
) -> list[dict]:
    """Find distinct fuel IDs within the threshold using a projected metre grid."""
    if isinstance(threshold_m, bool) or not math.isfinite(threshold_m) or threshold_m <= 0:
        raise ValueError("close distance must be positive and finite")
    grid = defaultdict(list)
    pairs = []
    for place in sorted((p for p in places if p.category == "fuel"), key=lambda p: p.stop_id):
        x, y = xy[place.stop_id]
        cell_x, cell_y = math.floor(x / threshold_m), math.floor(y / threshold_m)
        for i in range(cell_x - 1, cell_x + 2):
            for j in range(cell_y - 1, cell_y + 2):
                for other_id, other_x, other_y in grid[(i, j)]:
                    distance = math.hypot(x - other_x, y - other_y)
                    if distance <= threshold_m:
                        pairs.append({"stop_ids": [other_id, place.stop_id], "distance_m": round(distance, 3)})
        grid[(cell_x, cell_y)].append((place.stop_id, x, y))
    return sorted(pairs, key=lambda pair: pair["stop_ids"])


def percentile(values: list[float], fraction: float) -> float | None:
    """Linearly interpolate at fraction * (n - 1) in sorted observations."""
    if not math.isfinite(fraction) or not 0 <= fraction <= 1:
        raise ValueError("Percentile fraction must be between 0 and 1")
    if not values:
        return None
    ordered = sorted(values)
    index = fraction * (len(ordered) - 1)
    lower, upper = math.floor(index), math.ceil(index)
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (index - lower)


def fuel_gap_analysis(fuel: list[OSMPlace], progress: dict[str, float],
                      xy: dict[str, tuple[float, float]], route) -> dict:
    """Measure along-route gaps in projected metres, without altering candidates."""
    length = route.length
    ordered = sorted(fuel, key=lambda p: (progress[p.stop_id], p.stop_id))

    def endpoint(place):
        if place is None:
            return None
        return {
            "stop_id": place.stop_id,
            "name": place.name,
            "latitude": place.latitude,
            "longitude": place.longitude,
            "route_progress_km": round(progress[place.stop_id] / 1000, 3),
            "perpendicular_distance_m": round(route.distance(Point(xy[place.stop_id])), 3),
        }

    def interval(start, end, left, right):
        return {
            "start_km": round(start / 1000, 3),
            "end_km": round(end / 1000, 3),
            "gap_km": round((end - start) / 1000, 3),
            "start_station": endpoint(left),
            "end_station": endpoint(right),
        }

    gaps = [
        (progress[right.stop_id] - progress[left.stop_id], left, right)
        for left, right in zip(ordered, ordered[1:])
    ]
    gap_lengths = [gap for gap, _, _ in gaps]
    largest = sorted(gaps, key=lambda item: (-item[0], progress[item[1].stop_id],
                                             item[1].stop_id, item[2].stop_id))[:5]
    intervals = []
    if not ordered:
        intervals.append(interval(0, length, None, None))
    else:
        first, last = ordered[0], ordered[-1]
        if progress[first.stop_id] > 0:
            intervals.append(interval(0, progress[first.stop_id], None, first))
        for gap, left, right in gaps:
            if gap > 0:
                intervals.append(interval(progress[left.stop_id], progress[right.stop_id], left, right))
        if progress[last.stop_id] < length:
            intervals.append(interval(progress[last.stop_id], length, last, None))

    def in_km(value):
        return None if value is None else round(value / 1000, 3)

    return {
        "consecutive_gap_count": len(gaps),
        "maximum_consecutive_gap_km": in_km(max(gap_lengths) if gap_lengths else None),
        "median_consecutive_gap_km": in_km(percentile(gap_lengths, 0.5)),
        "p90_consecutive_gap_km": in_km(percentile(gap_lengths, 0.9)),
        "largest_consecutive_gaps": [
            interval(progress[left.stop_id], progress[right.stop_id], left, right)
            for _, left, right in largest
        ],
        "intervals_without_mapped_candidates": intervals,
        "note": (
            "Gaps measure projected route progress between mapped candidates, including "
            "separate route-end intervals when applicable. They are not driving-distance "
            "gaps. Missing mapped stations do not establish real-world absence."
        ),
    }


def audit(places: list[OSMPlace], geometry: dict, close_distance_m: float = 75) -> dict:
    route_bbox(geometry, padding_degrees=0)
    route = project_geometry(geojson_to_linestring(geometry))
    length = route.length
    if route.is_empty or not route.is_valid or not math.isfinite(length) or length <= 0:
        raise ValueError("Route must have a positive finite projected length")
    corridor = create_route_corridor(route, 5000)
    retained = filter_places_near_route(places, corridor)
    sections: list[list[OSMPlace]] = [[] for _ in range(SECTION_COUNT)]
    progress = {}
    xy = {}
    if retained:
        projected = project_geometry(points(
            [p.longitude for p in retained], [p.latitude for p in retained]
        ))
        positions = line_locate_point(route, projected)
        for place, point, position in zip(retained, projected, positions):
            position = min(length, max(0.0, float(position)))
            progress[place.stop_id] = position
            xy[place.stop_id] = (point.x, point.y)
            sections[section_for_progress(position, length) - 1].append(place)

    fuel = [p for p in retained if p.category == "fuel"]
    all_fuel = [p for p in places if p.category == "fuel"]

    def name_counts(stations):
        named = sum(bool(p.name and p.name.strip()) for p in stations)
        return {"with_name": named, "without_name": len(stations) - named}

    close_pairs = close_fuel_pairs(fuel, xy, close_distance_m)

    def sample(section: int, target: float):
        candidates = (p for p in sections[section - 1] if p.category == "fuel")
        ordered = sorted(candidates, key=lambda p: (abs(progress[p.stop_id] - target), p.stop_id))
        return [
            {"stop_id": p.stop_id, "name": p.name, "latitude": p.latitude,
             "longitude": p.longitude, "route_progress_km": round(progress[p.stop_id] / 1000, 3)}
            for p in ordered[:3]
        ]

    return {
        "input_records": len(places),
        "corridor_distance_m": 5000,
        "route_length_km": round(length / 1000, 3),
        "corridor_records": len(retained),
        "corridor_by_category": category_counts(retained),
        "sections": [
            {"section": i + 1, "start_km": round(length * i / SECTION_COUNT / 1000, 3),
             "end_km": round(length * (i + 1) / SECTION_COUNT / 1000, 3),
             "by_category": category_counts(section)}
            for i, section in enumerate(sections)
        ],
        "all_fuel_names": name_counts(all_fuel),
        "corridor_fuel_names": name_counts(fuel),
        "fuel_gap_analysis": fuel_gap_analysis(fuel, progress, xy, route),
        "fuel_samples": {
            "origin_section": sample(1, 0),
            "middle_section_5": sample(5, length * 0.45),
            "middle_section_6": sample(6, length * 0.55),
            "destination_section": sample(10, length),
        },
        "close_fuel_candidates": {
            "scope": "corridor",
            "threshold_m": close_distance_m,
            "pair_count": len(close_pairs),
            "pairs": close_pairs,
        },
        "warning": WARNING,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--places", type=Path, required=True, help="Existing ingestion JSONL")
    parser.add_argument("--route-geometry", type=Path, required=True, help="GeoJSON LineString or route JSON")
    parser.add_argument("--close-distance-m", type=float, default=75, help="Flag fuel pairs within this distance (default 75 m)")
    args = parser.parse_args()
    try:
        data = json.loads(args.route_geometry.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict):
            raise ValueError("Route JSON must be an object")
        report = audit(read_places(args.places), data.get("geometry", data), args.close_distance_m)
    except (OSError, ValueError) as exc:
        parser.exit(1, f"Coverage audit failed: {exc}\n")
    print(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
