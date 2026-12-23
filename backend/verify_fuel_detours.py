"""Live-check route detours and OSRM snapping for distributed fuel stations."""

import asyncio
import math
import sys

from shapely.geometry import Point

from app.geo import (
    create_route_corridor,
    filter_places_near_route,
    geojson_to_linestring,
    project_geometry,
)
from app.places import OverpassError, OSMPlace, discover_places
from app.routing import (
    RoutingError,
    calculate_detour_distance,
    calculate_detour_duration,
    get_route,
    get_route_distance_via_stop,
    resolve_location,
)


MAX_STATION_CHECKS = 5


def select_distributed_stations(
    stations: list[OSMPlace], projected_route, limit: int = MAX_STATION_CHECKS
) -> list[OSMPlace]:
    """Select distinct stations at evenly spaced positions among route candidates."""
    unique_stations = {station.stop_id: station for station in stations}
    ordered = sorted(
        unique_stations.values(),
        key=lambda station: (
            projected_route.project(
                project_geometry(Point(station.longitude, station.latitude))
            ),
            station.stop_id,
        ),
    )
    count = min(limit, len(ordered))
    if count == 0:
        return []
    if count == 1:
        indexes = [(len(ordered) - 1) // 2]
    else:
        indexes = [round(i * (len(ordered) - 1) / (count - 1)) for i in range(count)]
    return [ordered[index] for index in indexes]


def print_table(rows: list[tuple[str, ...]]) -> None:
    headers = (
        "Station name", "OSM ID", "Coordinates (lat, lon)", "Via km", "Via duration s",
        "Original km", "Original duration s", "Distance diff km", "Duration diff s",
        "Origin snap m", "Station snap m", "Destination snap m",
    )
    widths = (22, 16, 25, 12, 17, 14, 20, 17, 17, 15, 16, 19)
    print(" | ".join(header.ljust(width) for header, width in zip(headers, widths)))
    print("-+-".join("-" * width for width in widths))
    for row in rows:
        print(" | ".join(value[:width].ljust(width) for value, width in zip(row, widths)))


async def main() -> int:
    try:
        route = await get_route("Mumbai, India", "Panaji, Goa, India")
    except RoutingError as exc:
        print(f"Route provider failure: {exc}", file=sys.stderr)
        return 1

    try:
        discovered = await discover_places(route["geometry"])
    except OverpassError as exc:
        print(f"Overpass provider failure: {exc}", file=sys.stderr)
        return 1

    route_line = geojson_to_linestring(route["geometry"])
    projected_route = project_geometry(route_line)
    corridor = create_route_corridor(projected_route, buffer_distance_m=5_000)
    nearby = filter_places_near_route(discovered, corridor)
    fuel_stations = [place for place in nearby if place.category == "fuel"]
    selected = select_distributed_stations(fuel_stations, projected_route)
    print(
        f"Fuel candidates near route: {len(fuel_stations)}; "
        f"selected distinct stations: {len(selected)} (maximum {MAX_STATION_CHECKS})."
    )

    origin = resolve_location("Mumbai, India")
    destination = resolve_location("Panaji, Goa, India")
    original_waypoints = route.get("waypoints")
    original_endpoint_snaps = None
    if (
        isinstance(original_waypoints, list)
        and len(original_waypoints) == 2
        and all(isinstance(waypoint, dict) for waypoint in original_waypoints)
    ):
        origin_location = original_waypoints[0].get("location")
        destination_location = original_waypoints[1].get("location")
        if (
            isinstance(origin_location, list)
            and len(origin_location) == 2
            and isinstance(destination_location, list)
            and len(destination_location) == 2
        ):
            original_endpoint_snaps = (
                tuple(origin_location),
                tuple(destination_location),
            )
            print(
                "Original route snapped endpoints: "
                f"origin={original_endpoint_snaps[0]}, "
                f"destination={original_endpoint_snaps[1]}"
            )
    if original_endpoint_snaps is None:
        print("Original route waypoint locations unavailable; endpoint consistency cannot be compared.")

    rows = []
    successful_results = []
    failures = []
    for station in selected:
        station_coordinates = (station.longitude, station.latitude)
        try:
            via_result = await get_route_distance_via_stop(
                origin,
                station_coordinates,
                destination,
            )
            detour_km = calculate_detour_distance(
                via_result.distance_km,
                route["distance_km"],
            )
            detour_duration_seconds = calculate_detour_duration(
                via_result.duration_seconds,
                route["duration_seconds"],
            )
            rows.append((
                station.name if station.name is not None else "None",
                station.stop_id,
                f"({station.latitude:.6f}, {station.longitude:.6f})",
                f"{via_result.distance_km:.2f}",
                f"{via_result.duration_seconds:.1f}",
                f"{route['distance_km']:.2f}",
                f"{route['duration_seconds']:.1f}",
                f"{detour_km:.2f}",
                f"{detour_duration_seconds:.1f}",
                f"{via_result.origin_snap_distance_m:.1f}",
                f"{via_result.station_snap_distance_m:.1f}",
                f"{via_result.destination_snap_distance_m:.1f}",
            ))
            successful_results.append((station, via_result))
        except Exception as exc:
            failures.append((station.stop_id, type(exc).__name__, str(exc)))

    if rows:
        print_table(rows)
    else:
        print("No station route results to display.")
    for station, result in successful_results:
        print(
            f"Snapping for {station.stop_id}: "
            f"origin input={result.origin_input_location}, "
            f"snapped={result.origin_snapped_location}; "
            f"station input={result.station_input_location}, "
            f"snapped={result.station_snapped_location}; "
            f"destination input={result.destination_input_location}, "
            f"snapped={result.destination_snapped_location}"
        )
        if original_endpoint_snaps is not None:
            origin_matches = all(
                math.isclose(actual, baseline, rel_tol=0, abs_tol=1e-7)
                for actual, baseline in zip(
                    result.origin_snapped_location, original_endpoint_snaps[0]
                )
            )
            destination_matches = all(
                math.isclose(actual, baseline, rel_tol=0, abs_tol=1e-7)
                for actual, baseline in zip(
                    result.destination_snapped_location, original_endpoint_snaps[1]
                )
            )
            print(
                f"  Original/via-stop endpoint snap comparison: "
                f"origin={'match' if origin_matches else 'DIFFERENT'}, "
                f"destination={'match' if destination_matches else 'DIFFERENT'}"
            )
    for stop_id, error_type, message in failures:
        print(f"Station check failed for {stop_id} ({error_type}): {message}", file=sys.stderr)
    print(f"Successful station checks: {len(rows)}; failed station checks: {len(failures)}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
