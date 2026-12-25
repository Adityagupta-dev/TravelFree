import json
from dataclasses import asdict

import pytest
from shapely.geometry import LineString

from app.places import OSMPlace
from scripts import audit_osm_coverage as audit


def place(number, category="fuel", lon=72.88, lat=19.07, name=None):
    tags = {
        "fuel": {"amenity": "fuel"},
        "restaurant": {"amenity": "restaurant"},
        "cafe": {"amenity": "cafe"},
        "viewpoint": {"tourism": "viewpoint"},
        "historical_attraction": {"tourism": "attraction", "historic": "castle"},
        "natural_attraction": {"tourism": "attraction", "natural": "peak"},
        "tourist_attraction": {"tourism": "attraction"},
    }[category]
    if name is not None:
        tags["name"] = name
    return OSMPlace(f"node/{number}", "node", number, name, category, lat, lon, tags)


@pytest.mark.parametrize(("progress", "expected"), [
    (0, 1), (9.99, 1), (10, 2), (50, 6), (99.99, 10), (100, 10),
])
def test_section_assignment(progress, expected):
    assert audit.section_for_progress(progress, 100) == expected


@pytest.mark.parametrize(("progress", "length"), [
    (-1, 100), (101, 100), (0, 0), (float("nan"), 100), (0, float("inf")),
])
def test_invalid_section_inputs(progress, length):
    with pytest.raises(ValueError):
        audit.section_for_progress(progress, length)


def test_category_counts_include_zeros():
    assert audit.category_counts([place(1), place(2, "cafe"), place(3, "cafe")]) == {
        "fuel": 1, "restaurant": 0, "cafe": 2, "viewpoint": 0,
        "historical_attraction": 0, "natural_attraction": 0, "tourist_attraction": 0,
    }


def test_close_pairs_across_grid_cells_preserve_distinct_ids():
    places = [place(3), place(2), place(1), place(4, "cafe")]
    xy = {"node/1": (99, 0), "node/2": (101, 0), "node/3": (101, 0)}
    pairs = audit.close_fuel_pairs(places, xy, 10)
    assert pairs == [
        {"stop_ids": ["node/1", "node/2"], "distance_m": 2},
        {"stop_ids": ["node/1", "node/3"], "distance_m": 2},
        {"stop_ids": ["node/2", "node/3"], "distance_m": 0},
    ]
    assert len(places) == 4


@pytest.mark.parametrize("threshold", [0, -1, float("nan"), float("inf"), True])
def test_invalid_close_distance(threshold):
    with pytest.raises(ValueError):
        audit.close_fuel_pairs([], {}, threshold)


def test_audit_filters_and_reports_sections_samples_and_names(tmp_path):
    route = {"type": "LineString", "coordinates": [[72.88, 19.07], [73.08, 19.07]]}
    places = [
        place(1, name="Origin"), place(2, lon=72.98),
        place(3, lon=73.08, name="Destination"),
        place(4, "restaurant", lon=72.92), place(5, "cafe", lon=72.94),
        place(6, "viewpoint", lon=72.96), place(7, lon=74.0),
    ]
    path = tmp_path / "places.jsonl"
    original = "".join(json.dumps(asdict(p)) + "\n" for p in places)
    path.write_text(original, encoding="utf-8")
    result = audit.audit(audit.read_places(path), route)
    assert result["input_records"] == 7
    assert result["corridor_records"] == 6
    assert result["corridor_by_category"] == {
        "fuel": 3, "restaurant": 1, "cafe": 1, "viewpoint": 1,
        "historical_attraction": 0, "natural_attraction": 0, "tourist_attraction": 0,
    }
    assert len(result["sections"]) == 10
    for category in audit.CATEGORIES:
        assert sum(s["by_category"][category] for s in result["sections"]) == result["corridor_by_category"][category]
    assert result["corridor_fuel_names"] == {"with_name": 2, "without_name": 1}
    assert result["fuel_samples"]["origin_section"][0]["stop_id"] == "node/1"
    assert result["fuel_samples"]["destination_section"][0]["stop_id"] == "node/3"
    assert result["fuel_samples"]["middle_section_5"] or result["fuel_samples"]["middle_section_6"]
    assert "operating status" in result["warning"]
    assert path.read_text(encoding="utf-8") == original


def test_read_places_rejects_duplicate_and_malformed_records(tmp_path):
    path = tmp_path / "places.jsonl"
    row = json.dumps(asdict(place(1)))
    path.write_text(row + "\n" + row + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="line 2.*duplicate"):
        audit.read_places(path)
    path.write_text("{broken\n", encoding="utf-8")
    with pytest.raises(ValueError, match="line 1"):
        audit.read_places(path)


@pytest.mark.parametrize(("values", "fraction", "expected"), [
    ([], 0.9, None), ([4], 0.9, 4), ([30, 0, 20, 10], 0.5, 15),
    ([30, 0, 20, 10], 0.9, 27), ([2, 8], 0, 2), ([2, 8], 1, 8),
])
def test_percentile_interpolates_sorted_values(values, fraction, expected):
    result = audit.percentile(values, fraction)
    if expected is None:
        assert result is None
    else:
        assert result == pytest.approx(expected)


@pytest.mark.parametrize("fraction", [-0.1, 1.1, float("nan")])
def test_percentile_rejects_invalid_fraction(fraction):
    with pytest.raises(ValueError):
        audit.percentile([1, 2], fraction)


def test_fuel_gaps_sort_by_progress_and_include_endpoint_distances():
    route = LineString([(0, 0), (100_000, 0)])
    stations = [place(3), place(1), place(4), place(2)]
    progress = {"node/1": 10_000, "node/2": 20_000, "node/3": 50_000, "node/4": 90_000}
    xy = {key: (value, 300) for key, value in progress.items()}
    result = audit.fuel_gap_analysis(stations, progress, xy, route)
    assert result["consecutive_gap_count"] == 3
    assert result["maximum_consecutive_gap_km"] == 40
    assert result["median_consecutive_gap_km"] == 30
    assert result["p90_consecutive_gap_km"] == 38
    largest = result["largest_consecutive_gaps"][0]
    assert largest["start_station"]["stop_id"] == "node/3"
    assert largest["end_station"]["stop_id"] == "node/4"
    assert largest["start_station"]["perpendicular_distance_m"] == 300
    assert largest["end_station"]["latitude"] == stations[2].latitude
    assert [i["gap_km"] for i in result["intervals_without_mapped_candidates"]] == [10, 10, 30, 40, 10]
    assert result["intervals_without_mapped_candidates"][0]["start_station"] is None
    assert result["intervals_without_mapped_candidates"][-1]["end_station"] is None


def test_fuel_gaps_with_zero_or_one_candidate():
    route = LineString([(0, 0), (100_000, 0)])
    empty = audit.fuel_gap_analysis([], {}, {}, route)
    assert empty["maximum_consecutive_gap_km"] is None
    assert empty["median_consecutive_gap_km"] is None
    assert empty["p90_consecutive_gap_km"] is None
    assert empty["largest_consecutive_gaps"] == []
    assert empty["intervals_without_mapped_candidates"] == [{
        "start_km": 0, "end_km": 100, "gap_km": 100, "start_station": None, "end_station": None,
    }]
    one = audit.fuel_gap_analysis([place(1)], {"node/1": 25_000}, {"node/1": (25_000, 0)}, route)
    assert one["consecutive_gap_count"] == 0
    assert [i["gap_km"] for i in one["intervals_without_mapped_candidates"]] == [25, 75]


def test_coincident_progress_keeps_both_records():
    route = LineString([(0, 0), (10_000, 0)])
    result = audit.fuel_gap_analysis(
        [place(2), place(1)], {"node/1": 5000, "node/2": 5000},
        {"node/1": (5000, 1), "node/2": (5000, -1)}, route,
    )
    assert result["maximum_consecutive_gap_km"] == 0
    assert result["largest_consecutive_gaps"][0]["start_station"]["stop_id"] == "node/1"
    assert len(result["intervals_without_mapped_candidates"]) == 2
