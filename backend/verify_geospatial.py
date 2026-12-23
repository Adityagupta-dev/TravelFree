"""Live verification of route-based OSM discovery and corridor filtering."""

import asyncio
from collections import Counter
import sys

from app.geo import (
    create_route_corridor,
    filter_places_near_route,
    geojson_to_linestring,
    project_geometry,
)
from app.places import OverpassError, discover_places
from app.routing import RoutingError, get_route


async def main() -> int:
    try:
        route = await get_route("Mumbai, India", "Panaji, Goa, India")
    except RoutingError as exc:
        print(f"Route provider failure: {exc}")
        return 1

    route_line = geojson_to_linestring(route["geometry"])
    projected_route = project_geometry(route_line)
    corridor = create_route_corridor(projected_route, buffer_distance_m=5_000)

    try:
        discovered_places = await discover_places(route["geometry"])
    except OverpassError as exc:
        print(f"Overpass provider failure: {exc}")
        return 1

    retained_places = filter_places_near_route(discovered_places, corridor)
    before_counts = Counter(place.category for place in discovered_places)
    after_counts = Counter(place.category for place in retained_places)
    reduction = (
        (len(discovered_places) - len(retained_places)) / len(discovered_places) * 100
        if discovered_places
        else None
    )

    print(f"Total discovered places: {len(discovered_places)}")
    print(f"Total retained places: {len(retained_places)}")
    print("Counts by category before filtering:")
    for category, count in sorted(before_counts.items()):
        print(f"  {category}: {count}")
    print("Counts by category after filtering:")
    for category, count in sorted(after_counts.items()):
        print(f"  {category}: {count}")
    if reduction is None:
        print("Percentage reduction: N/A (no places discovered)")
    else:
        print(f"Percentage reduction: {reduction:.1f}%")

    print("Five sample retained places:")
    for place in retained_places[:5]:
        print(
            f"  id={place.stop_id}, name={place.name!r}, category={place.category}, "
            f"coordinates=({place.latitude}, {place.longitude})"
        )
    if not retained_places:
        print("  (none)")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
