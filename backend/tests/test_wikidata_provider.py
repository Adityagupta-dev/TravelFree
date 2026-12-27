from copy import deepcopy
from datetime import datetime, timezone

import pytest

from app.places import OSMPlace
from app.wikidata_provider import normalize_wikidata_entity, parse_wikidata_response

NOW = datetime(2026, 12, 27, 12, tzinfo=timezone.utc)
EARTH = "http://www.wikidata.org/entity/Q2"
GREGORIAN = "http://www.wikidata.org/entity/Q1985727"


def statement(prop, datatype, value_type, value, rank="normal"):
    return {"rank": rank, "mainsnak": {
        "property": prop, "snaktype": "value", "datatype": datatype,
        "datavalue": {"type": value_type, "value": value},
    }}


def item_claim(prop, qid, rank="normal"):
    return statement(prop, "wikibase-item", "wikibase-entityid",
                     {"entity-type": "item", "id": qid, "numeric-id": int(qid[1:])}, rank)


def coordinate(lat=18, lon=73):
    return statement("P625", "globe-coordinate", "globecoordinate",
                     {"latitude": lat, "longitude": lon, "globe": EARTH, "precision": 0.001})


def inception(time="+1600-00-00T00:00:00Z", precision=9):
    return statement("P571", "time", "time", {
        "time": time, "precision": precision, "calendarmodel": GREGORIAN,
        "before": 0, "after": 0, "timezone": 0,
    })


@pytest.fixture
def place():
    return OSMPlace("way/123", "way", 123, "Example Fort", "historical_attraction",
                    18.0, 73.0, {"wikidata": "Q123"})


@pytest.fixture
def entity():
    return {
        "id": "Q123", "type": "item", "lastrevid": 456,
        "labels": {"en": {"language": "en", "value": "Example Fort"},
                   "hi": {"language": "hi", "value": "उदाहरण किला"},
                   "fr": {"language": "fr", "value": "Fort"}},
        "aliases": {"en": [{"language": "en", "value": "Old Fort"}],
                    "hi": [{"language": "hi", "value": "पुराना किला"}]},
        "descriptions": {"en": {"language": "en", "value": "A fort"},
                         "hi": {"language": "hi", "value": "एक किला"}},
        "claims": {
            "P31": [item_claim("P31", "Q570116")],
            "P17": [item_claim("P17", "Q668")],
            "P625": [coordinate()], "P571": [inception()],
            "P1435": [item_claim("P1435", "Q12345")],
        },
    }


def parse(entity, place):
    return parse_wikidata_response({"entities": {"Q123": entity}}, place, retrieved_at=NOW)


def test_valid_response_normalizes_and_preserves_provenance(entity, place):
    normalized = normalize_wikidata_entity(entity)
    assert normalized.labels == {"en": "Example Fort", "hi": "उदाहरण किला"}
    assert normalized.aliases["hi"] == ("पुराना किला",)
    assert normalized.country_ids == ("Q668",)
    assert normalized.coordinates == ((18.0, 73.0),)
    result = parse(entity, place)
    assert (result.status, result.evidence, result.entity_id) == ("matched", "corroborated", "Q123")
    assert [(f.kind, f.value) for f in result.facts] == [
        ("description", "A fort"), ("description", "एक किला"), ("instance_of", "Q570116"),
        ("inception", "1600"), ("heritage_designation", "Q12345"),
    ]
    assert [f.source.language for f in result.facts[:2]] == ["en", "hi"]
    for fact in result.facts:
        assert fact.source.provider == "wikidata"
        assert fact.source.entity_id == "Q123"
        assert str(fact.source.url) == "https://www.wikidata.org/wiki/Q123"
        assert fact.source.retrieved_at == NOW
        assert fact.source.revision_id == "456"


def test_missing_entity_wrong_id_and_malformed_response(entity, place):
    assert parse({"id": "Q123", "missing": ""}, place).status == "unmatched"
    assert parse({**entity, "id": "Q456"}, place).status == "unmatched"
    assert parse({**entity, "id": "Q0"}, place).status == "unavailable"
    for response in ({}, None, {"entities": {}}, {"entities": []}):
        assert parse_wikidata_response(response, place, retrieved_at=NOW).status == "unavailable"


def test_missing_labels_descriptions_and_claims(entity, place):
    sparse = {"id": "Q123", "type": "item"}
    result = parse(sparse, place)
    assert result.evidence == "reference_only" and result.facts == []
    result = parse({**sparse, "labels": entity["labels"]}, place)
    assert result.evidence == "corroborated" and result.facts == []


def test_aliases_are_used_for_exact_identity(entity, place):
    entity["labels"] = {}
    entity["aliases"] = {"en": [{"language": "en", "value": "Example Fort"}]}
    assert parse(entity, place).evidence == "corroborated"


@pytest.mark.parametrize("bad", [
    coordinate(91, 73), coordinate(float("nan"), 73), coordinate(True, 73),
    statement("P625", "globe-coordinate", "globecoordinate", {"latitude": 18, "longitude": 73, "globe": "Mars"}),
    statement("P625", "string", "string", "18,73"),
])
def test_malformed_coordinates_prevent_corroboration(entity, place, bad):
    entity["claims"]["P625"] = [bad]
    assert normalize_wikidata_entity(entity).coordinates == ()
    result = parse(entity, place)
    assert result.status == "ambiguous" and not result.facts


@pytest.mark.parametrize("claim", [
    inception("+2020-02-30T00:00:00Z", 11),
    inception("-0500-01-01T00:00:00Z", 11),
    inception("+2020-00-00T00:00:00Z", 11),
    inception("+2020-01-01T00:00:00Z", 8),
    inception("invalid", 9),
])
def test_invalid_or_unsupported_dates_not_emitted(entity, place, claim):
    entity["claims"]["P571"] = [claim]
    assert not any(f.kind == "inception" for f in parse(entity, place).facts)


def test_date_precision_and_preferred_rank(entity, place):
    entity["claims"]["P571"] = [inception(), {**inception("+1700-03-00T00:00:00Z", 10), "rank": "preferred"}]
    assert [f.value for f in parse(entity, place).facts if f.kind == "inception"] == ["1700-03"]


def test_unsupported_claim_types_and_malformed_entries(entity, place):
    entity["claims"] = {
        "P31": [None, {"rank": "normal", "mainsnak": []},
                statement("P31", "string", "string", "castle")],
        "P17": [item_claim("P17", "Q668", "deprecated")],
        "P1435": [statement("P1435", "wikibase-item", "wikibase-entityid",
                             {"entity-type": "item", "id": "Q123", "numeric-id": 456})],
    }
    normalized = normalize_wikidata_entity(entity)
    assert normalized.instance_ids == normalized.country_ids == normalized.heritage_ids == ()
    result = parse(entity, place)
    assert result.status == "ambiguous" and not result.facts


def test_reference_only_and_conflicting_identity_never_emit_facts(entity, place):
    entity["labels"] = {}
    entity["aliases"] = {}
    entity["claims"].pop("P625")
    entity["claims"].pop("P31")
    result = parse(entity, place)
    assert result.evidence == "reference_only" and not result.facts
    entity["labels"] = {"en": {"language": "en", "value": "Different Fort"}}
    result = parse(entity, place)
    assert (result.status, result.evidence, result.facts) == ("ambiguous", "conflicting", [])


def test_conflicting_coordinates_and_multiple_points_do_not_emit_facts(entity, place):
    entity["claims"]["P625"] = [coordinate(19, 73)]
    assert parse(entity, place).status == "ambiguous"
    entity["claims"]["P625"].append(coordinate())
    result = parse(entity, place)
    assert result.status == "ambiguous" and not result.facts


def test_returned_id_checked_before_missing_or_conflicting_evidence(entity, place):
    assert parse({"id": "Q456", "missing": ""}, place).evidence == "conflicting"
    assert parse({"missing": ""}, place).status == "unavailable"
    entity["id"] = "Q456"
    entity["claims"]["P625"].append(coordinate(19, 73))
    result = parse(entity, place)
    assert result.status == "unmatched" and result.evidence == "conflicting"
    assert not result.facts


@pytest.mark.parametrize("classes", [
    ["Q23413"], ["Q570116", "Q23413"], ["Q570116", "Q11707"],
])
def test_unknown_and_multiple_classes_withhold_facts(entity, place, classes):
    entity["claims"]["P31"] = [item_claim("P31", qid) for qid in classes]
    result = parse(entity, place)
    assert result.status == "ambiguous" and not result.facts


def test_known_incompatible_class_remains_conflicting(entity, place):
    entity["claims"]["P31"] = [item_claim("P31", "Q11707"), item_claim("P31", "Q23413")]
    result = parse(entity, place)
    assert result.evidence == "conflicting" and not result.facts


@pytest.mark.parametrize("prop", ["P31", "P625"])
def test_malformed_identity_claim_alongside_valid_claim(entity, place, prop):
    entity["claims"][prop].append({"rank": "normal", "mainsnak": None})
    result = parse(entity, place)
    assert result.status == "ambiguous" and not result.facts


@pytest.mark.parametrize("field, value", [
    ("labels", {"en": {"language": "hi", "value": "Example Fort"}}),
    ("aliases", {"en": [None]}),
    ("labels", {"en": {"language": "en", "value": " "}}),
])
def test_malformed_identity_text_withholds_facts(entity, place, field, value):
    entity[field] = value
    assert parse(entity, place).status == "ambiguous"


def test_qualified_claims_are_not_emitted_as_current(entity, place):
    ended = {"P582": [{"snaktype": "value"}]}
    entity["claims"]["P1435"][0]["qualifiers"] = ended
    entity["claims"]["P571"][0]["qualifiers"] = {"P1319": [{"snaktype": "value"}]}
    result = parse(entity, place)
    assert result.status == "matched"
    assert not any(f.kind in ("heritage_designation", "inception") for f in result.facts)


def test_qualified_identity_claim_cannot_corroborate(entity, place):
    entity["claims"]["P625"][0]["qualifiers"] = {"P585": [{"snaktype": "value"}]}
    result = parse(entity, place)
    assert result.status == "ambiguous" and not result.facts


@pytest.mark.parametrize("time, precision, expected", [
    ("+2020-02-29T00:00:00Z", 11, "2020-02-29"),
    ("+2019-02-29T00:00:00Z", 11, None),
    ("+2020-99-99T00:00:00Z", 9, None),
    ("+2020-02-30T00:00:00Z", 10, None),
    ("+2020-00-01T00:00:00Z", 9, None),
    ("+0000-00-00T00:00:00Z", 9, None),
    ("+2020-00-00T00:00:00Z", 9, "2020"),
    ("+2020-02-00T00:00:00Z", 10, "2020-02"),
])
def test_complete_date_validation(entity, place, time, precision, expected):
    entity["claims"]["P571"] = [inception(time, precision)]
    dates = [f.value for f in parse(entity, place).facts if f.kind == "inception"]
    assert dates == ([expected] if expected else [])


@pytest.mark.parametrize("revision", [True, -1, "456", 10**201, {}, None])
def test_invalid_revision_metadata_is_absent(entity, place, revision):
    entity["lastrevid"] = revision
    result = parse(entity, place)
    assert result.facts and all(f.source.revision_id is None for f in result.facts)


@pytest.fixture
def reis_magos():
    place = OSMPlace(
        "way/194550880", "way", 194550880, "Reis Magos Fort",
        "historical_attraction", 15.4964846, 73.8091247,
        {"wikidata": "Q10283654"},
    )
    entity = {
        "id": "Q10283654", "type": "item", "lastrevid": 456,
        "labels": {"en": {"language": "en", "value": "Fort Reis Magos"}},
        "aliases": {"en": [{"language": "en", "value": "Reis Magos Fort"}]},
        "descriptions": {"en": {"language": "en", "value": "A fortress"}},
        "claims": {
            "P31": [item_claim("P31", "Q57831")],
            "P625": [coordinate(15.4965846, 73.8091247)],
        },
    }
    return place, entity


def test_reis_magos_fort_corroborates_with_fortress_class(reis_magos):
    place, entity = reis_magos
    result = parse_wikidata_response(
        {"entities": {"Q10283654": entity}}, place, retrieved_at=NOW,
    )
    assert (result.status, result.evidence, result.entity_id, result.matched_by) == (
        "matched", "corroborated", "Q10283654", "osm_wikidata_tag",
    )
    assert [(f.kind, f.value) for f in result.facts] == [
        ("description", "A fortress"), ("instance_of", "Q57831"),
    ]
    for fact in result.facts:
        assert fact.source.entity_id == "Q10283654"
        assert str(fact.source.url) == "https://www.wikidata.org/wiki/Q10283654"
        assert fact.source.retrieved_at == NOW
        assert fact.source.revision_id == "456"


@pytest.mark.parametrize(("extra_class", "evidence"), [
    ("Q23413", None), ("Q11707", "conflicting"),
])
def test_fortress_with_unknown_or_incompatible_class(reis_magos, extra_class, evidence):
    place, entity = reis_magos
    entity["claims"]["P31"].append(item_claim("P31", extra_class))
    result = parse_wikidata_response(
        {"entities": {"Q10283654": entity}}, place, retrieved_at=NOW,
    )
    assert (result.status, result.evidence, result.facts) == ("ambiguous", evidence, [])


@pytest.mark.parametrize(("conflict", "status"), [
    ("name", "ambiguous"), ("coordinates", "ambiguous"), ("id", "unmatched"),
])
def test_fortress_still_rejects_identity_conflicts(reis_magos, conflict, status):
    place, entity = reis_magos
    if conflict == "name":
        entity["aliases"] = {}
    elif conflict == "coordinates":
        entity["claims"]["P625"] = [coordinate(16, 73.8091247)]
    else:
        entity["id"] = "Q123"
    result = parse_wikidata_response(
        {"entities": {"Q10283654": entity}}, place, retrieved_at=NOW,
    )
    assert (result.status, result.evidence, result.facts) == (status, "conflicting", [])
