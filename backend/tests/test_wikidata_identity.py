from dataclasses import replace
import math

import pytest
from pydantic import ValidationError

from app.enrichment import (
    PlaceEnrichment, WikidataIdentity, _identity_distance_m, validate_wikidata_identity,
)
from app.places import OSMPlace


@pytest.fixture
def place():
    return OSMPlace(
        stop_id="way/123", osm_type="way", osm_id=123, name="Example Fort",
        category="historical_attraction", latitude=18.0, longitude=73.0,
        tags={"wikidata": "Q123"},
    )


def entity(**updates):
    return {
        "entity_id": "Q123", "labels": ["Example Fort"],
        "latitude": 18.0, "longitude": 73.0, "category": "historical_attraction",
        **updates,
    }


def test_explicit_reference_matches(place):
    result = validate_wikidata_identity(place, WikidataIdentity.model_validate(entity()))
    assert (result.status, result.reason, result.entity_id) == ("matched", "explicit_reference", "Q123")


def test_missing_reference_never_matches_by_name(place):
    result = validate_wikidata_identity(replace(place, tags={}), entity())
    assert (result.status, result.reason, result.entity_id) == ("unmatched", "missing_reference", None)


@pytest.mark.parametrize("reference", ["Q0", "Q01", "q123", "Q123;Q456", " Q123 ", 123])
def test_malformed_reference(place, reference):
    result = validate_wikidata_identity(replace(place, tags={"wikidata": reference}), entity())
    assert (result.status, result.reason) == ("unmatched", "invalid_reference")


def test_entity_id_mismatch(place):
    result = validate_wikidata_identity(place, entity(entity_id="Q456"))
    assert (result.status, result.reason, result.entity_id) == ("unmatched", "id_mismatch", None)


@pytest.mark.parametrize(("updates", "reason"), [
    ({"labels": ["Another Fort"]}, "name_conflict"),
    ({"category": "restaurant"}, "category_conflict"),
    ({"latitude": 19.0}, "coordinate_conflict"),
])
def test_conflicting_evidence_is_ambiguous(place, updates, reason):
    result = validate_wikidata_identity(place, entity(**updates))
    assert (result.status, result.reason, result.entity_id) == ("ambiguous", reason, None)


def test_missing_coordinates_labels_and_category_allow_explicit_reference(place):
    result = validate_wikidata_identity(place, {"entity_id": "Q123"})
    assert result.status == "matched"
    assert validate_wikidata_identity(place, entity(latitude=None, longitude=None)).status == "matched"
    assert validate_wikidata_identity(place, entity(labels=[])).status == "matched"
    assert validate_wikidata_identity(replace(place, name=None), entity()).status == "matched"


def test_exact_normalized_label_or_alias_matches(place):
    assert validate_wikidata_identity(place, entity(labels=["Other", "  EXAMPLE   Fort "])).status == "matched"
    assert validate_wikidata_identity(place, entity(labels=["Example Forts"])).reason == "name_conflict"


@pytest.mark.parametrize("record", [
    None, [], {}, {"entity_id": "Q0"}, entity(labels="Example Fort"),
    entity(labels=[None]), entity(latitude=None), entity(latitude=float("nan")),
    entity(longitude=181), entity(latitude=True), entity(category="unknown"),
    entity(unexpected="value"),
])
def test_malformed_entity_is_ambiguous(place, record):
    result = validate_wikidata_identity(place, record)
    assert (result.status, result.reason, result.entity_id) == ("ambiguous", "malformed_entity", None)


def test_invalid_place_coordinates_are_rejected(place):
    assert validate_wikidata_identity(replace(place, latitude=float("nan")), entity()).reason == "invalid_place"


def test_spatial_matching_method_is_no_longer_supported():
    with pytest.raises(ValidationError):
        PlaceEnrichment(stop_id="way/123", status="matched", entity_id="Q123", matched_by="spatial_name_category")


def test_haversine_identical_and_antimeridian():
    assert _identity_distance_m(18, 73, 18, 73) == 0
    assert _identity_distance_m(0, 179.9, 0, -179.9) == pytest.approx(22238.99, abs=0.1)
    assert _identity_distance_m(90, 0, 90, 180) == pytest.approx(0, abs=1e-6)


def test_longitude_distance_shrinks_at_high_latitudes():
    equator = _identity_distance_m(0, 0, 0, 1)
    assert equator == pytest.approx(111194.93, abs=0.1)
    assert _identity_distance_m(60, 0, 60, 1) == pytest.approx(equator / 2, rel=1e-4)
    assert _identity_distance_m(85, 0, 85, 1) < equator / 10


@pytest.mark.parametrize(("category", "limit"), [
    ("fuel", 100), ("restaurant", 100), ("cafe", 100), ("viewpoint", 250),
    ("historical_attraction", 500), ("natural_attraction", 1000), ("tourist_attraction", 500),
])
@pytest.mark.parametrize(("offset", "status"), [(-0.01, "matched"), (0, "matched"), (0.01, "ambiguous")])
def test_category_distance_boundaries(place, category, limit, offset, status):
    # Travel north on the same meridian using the implementation's sphere radius.
    latitude = math.degrees((limit + offset) / 6_371_000)
    local = replace(place, latitude=0, longitude=0, category=category)
    result = validate_wikidata_identity(local, entity(latitude=latitude, longitude=0, category=category))
    assert result.status == status
    if status == "ambiguous":
        assert (result.reason, result.evidence) == ("coordinate_conflict", "conflicting")


@pytest.mark.parametrize(("osm_category", "entity_category", "compatible"), [
    ("historical_attraction", "tourist_attraction", True),
    ("tourist_attraction", "historical_attraction", True),
    ("natural_attraction", "tourist_attraction", True),
    ("historical_attraction", "natural_attraction", False),
    ("cafe", "restaurant", False),
    ("viewpoint", "tourist_attraction", False),
])
def test_narrow_category_compatibility(place, osm_category, entity_category, compatible):
    result = validate_wikidata_identity(replace(place, category=osm_category), entity(category=entity_category))
    assert (result.status == "matched") == compatible
    if not compatible:
        assert result.reason == "category_conflict"


def test_reference_only_and_corroborated_evidence(place):
    reference = validate_wikidata_identity(place, {"entity_id": "Q123"})
    assert (reference.status, reference.evidence, reference.can_provide_facts) == ("matched", "reference_only", False)
    assert validate_wikidata_identity(place, entity(labels=[], latitude=None, longitude=None)).evidence == "reference_only"
    assert validate_wikidata_identity(place, entity(labels=[], category=None)).evidence == "reference_only"
    by_name = validate_wikidata_identity(place, {"entity_id": "Q123", "labels": ["Example Fort"]})
    by_location_and_category = validate_wikidata_identity(place, entity(labels=[]))
    for result in (by_name, by_location_and_category):
        assert result.evidence == "corroborated" and result.can_provide_facts


def test_conflict_precedence_is_deterministic(place):
    conflicting = entity(labels=["Other"], category="restaurant", latitude=19)
    assert validate_wikidata_identity(place, conflicting).reason == "name_conflict"
    conflicting["labels"] = ["Example Fort"]
    assert validate_wikidata_identity(place, conflicting).reason == "category_conflict"
    conflicting["category"] = "historical_attraction"
    assert validate_wikidata_identity(place, conflicting).reason == "coordinate_conflict"
    conflicting["entity_id"] = "Q456"
    assert validate_wikidata_identity(place, conflicting).reason == "id_mismatch"
    conflicting["latitude"] = 100
    assert validate_wikidata_identity(place, conflicting).reason == "malformed_entity"
