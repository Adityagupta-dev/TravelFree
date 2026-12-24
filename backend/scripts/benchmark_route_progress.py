"""Compare scalar and batch route progress locally using synthetic places."""

import argparse
import json
import math
from statistics import median
from time import perf_counter

from app.geo import (
    batch_route_progress_km, geojson_to_linestring, project_geometry, route_progress_km,
)
from app.places import OSMPlace


def synthetic_dataset():
    """Create a repeatable, bent route and 1,279 synthetic places."""
    geometry = {
        "type": "LineString",
        "coordinates": [
            [72.8777 + 0.9501 * i / 8041,
             19.076 - 3.5851 * i / 8041 + 0.015 * math.sin(i / 90)]
            for i in range(8042)
        ],
    }
    places = []
    for i in range(1279):
        longitude, latitude = geometry["coordinates"][round(i * 8041 / 1278)]
        places.append(OSMPlace(
            f"node/{i + 1}", "node", i + 1, None, "fuel" if i % 8 == 0 else "cafe",
            latitude + 0.001 * math.sin(i), longitude, {},
        ))
    return geometry, places


def scalar_progress(geometry, places):
    route = project_geometry(geojson_to_linestring(geometry))
    return [route_progress_km(route, place) for place in places]


def selection_ids(progress, places, limit=100):
    ordered = sorted(zip(progress, places), key=lambda item: (item[0], item[1].stop_id))
    if len(ordered) <= limit:
        return [place.stop_id for _, place in ordered]
    return [
        ordered[round(i * (len(ordered) - 1) / (limit - 1))][1].stop_id
        for i in range(limit)
    ]


def benchmark(geometry, places, runs=3):
    if runs < 1 or not places:
        raise ValueError("A positive run count and non-empty places are required")
    scalar_ms, batch_ms = [], []
    max_error = 0.0
    matching_selection = True
    for _ in range(runs):
        start = perf_counter()
        scalar = scalar_progress(geometry, places)
        scalar_ms.append((perf_counter() - start) * 1000)
        start = perf_counter()
        batch = batch_route_progress_km(geometry, places)
        batch_ms.append((perf_counter() - start) * 1000)
        max_error = max(max_error, max(abs(a - b) for a, b in zip(scalar, batch)))
        matching_selection &= selection_ids(scalar, places) == selection_ids(batch, places)
    scalar_median, batch_median = median(scalar_ms), median(batch_ms)
    return {
        "synthetic_places": len(places), "runs": runs,
        "scalar_ms": [round(v, 3) for v in scalar_ms],
        "batch_ms": [round(v, 3) for v in batch_ms],
        "scalar_median_ms": round(scalar_median, 3),
        "batch_median_ms": round(batch_median, 3),
        "speedup": round(scalar_median / batch_median, 2),
        "max_absolute_difference_km": max_error,
        "selected_ids_match": matching_selection,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=3)
    args = parser.parse_args()
    if args.runs < 1:
        parser.error("--runs must be positive")
    print(json.dumps(benchmark(*synthetic_dataset(), runs=args.runs), indent=2))


if __name__ == "__main__":
    main()
