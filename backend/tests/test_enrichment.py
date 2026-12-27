from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from app.enrichment import EnrichmentFact, EnrichmentSource, PlaceEnrichment


def source_data(**updates):
    return {
        "provider": "wikidata",
        "entity_id": "Q123",
        "url": "https://www.wikidata.org/wiki/Q123",
        "retrieved_at": "2026-12-27T12:00:00Z",
        **updates,
    }


def fact_data(**updates):
    return {"kind": "description", "value": "A historic fort", "source": source_data(), **updates}


def matched_data(**updates):
    return {
        "stop_id": "way/123",
        "status": "matched",
        "entity_id": "Q123",
        "matched_by": "osm_wikidata_tag",
        "evidence": "corroborated",
        "facts": [fact_data()],
        **updates,
    }


def test_valid_models_preserve_typed_provenance():
    result = PlaceEnrichment.model_validate(matched_data())
    assert isinstance(result.facts[0], EnrichmentFact)
    assert isinstance(result.facts[0].source, EnrichmentSource)
    assert result.facts[0].source.retrieved_at == datetime(2026, 12, 27, 12, tzinfo=timezone.utc)
    assert str(result.facts[0].source.url) == "https://www.wikidata.org/wiki/Q123"
    assert PlaceEnrichment.model_validate_json(result.model_dump_json()) == result
    assert PlaceEnrichment.model_validate(matched_data(facts=[])).facts == []


@pytest.mark.parametrize("entity_id", ["", "Q0", "Q01", "q123", "P123", "Q12x", "Q" + "1" * 21])
def test_invalid_wikidata_ids_rejected_in_result_and_source(entity_id):
    with pytest.raises(ValidationError):
        PlaceEnrichment.model_validate(matched_data(entity_id=entity_id))
    with pytest.raises(ValidationError):
        EnrichmentSource.model_validate(source_data(entity_id=entity_id))


def test_fact_requires_provenance_and_supported_provider():
    with pytest.raises(ValidationError):
        EnrichmentFact.model_validate({"kind": "description", "value": "A fort"})
    with pytest.raises(ValidationError):
        EnrichmentFact.model_validate(fact_data(source=None))
    with pytest.raises(ValidationError):
        EnrichmentSource.model_validate(source_data(provider="wikipedia"))


@pytest.mark.parametrize("timestamp", ["2026-12-27T12:00:00", "not a date", datetime(2026, 1, 1)])
def test_retrieval_time_requires_timezone(timestamp):
    with pytest.raises(ValidationError):
        EnrichmentSource.model_validate(source_data(retrieved_at=timestamp))


@pytest.mark.parametrize("url", ["not a url", "ftp://example.org/file", "https://", "example.org"])
def test_malformed_urls_rejected(url):
    with pytest.raises(ValidationError):
        EnrichmentSource.model_validate(source_data(url=url))
    with pytest.raises(ValidationError):
        EnrichmentSource.model_validate(source_data(license_url=url))


@pytest.mark.parametrize("value", ["", "   ", "x" * 1001])
def test_fact_text_is_nonempty_and_bounded(value):
    with pytest.raises(ValidationError):
        EnrichmentFact.model_validate(fact_data(value=value))


def test_other_text_limits_and_whitespace():
    assert EnrichmentFact.model_validate(fact_data(value="  A fort  ")).value == "A fort"
    with pytest.raises(ValidationError):
        EnrichmentSource.model_validate(source_data(attribution="x" * 1001))
    with pytest.raises(ValidationError):
        EnrichmentSource.model_validate(source_data(language="x" * 201))
    with pytest.raises(ValidationError):
        PlaceEnrichment.model_validate(matched_data(stop_id="x" * 201))


@pytest.mark.parametrize("status", ["unmatched", "ambiguous", "unavailable"])
def test_nonmatched_statuses_cannot_carry_match_data(status):
    assert PlaceEnrichment(stop_id="node/1", status=status).facts == []
    for fields in ({"entity_id": "Q123"}, {"matched_by": "osm_wikidata_tag"}, {"facts": [fact_data()]}):
        with pytest.raises(ValidationError):
            PlaceEnrichment.model_validate({"stop_id": "node/1", "status": status, **fields})


@pytest.mark.parametrize("fields", [{"entity_id": None}, {"matched_by": None}, {"entity_id": "Q456"}])
def test_matched_requires_identity_method_and_consistent_fact_sources(fields):
    with pytest.raises(ValidationError):
        PlaceEnrichment.model_validate(matched_data(**fields))


def test_unknown_fields_and_methods_are_rejected():
    with pytest.raises(ValidationError):
        PlaceEnrichment.model_validate(matched_data(matched_by="name_only"))
    with pytest.raises(ValidationError):
        EnrichmentSource.model_validate(source_data(unexpected="value"))


def test_only_corroborated_matches_can_carry_facts():
    assert PlaceEnrichment.model_validate(matched_data()).facts
    assert not PlaceEnrichment.model_validate(matched_data(evidence="reference_only", facts=[])).facts
    for evidence in (None, "reference_only", "conflicting"):
        with pytest.raises(ValidationError):
            PlaceEnrichment.model_validate(matched_data(evidence=evidence))
    with pytest.raises(ValidationError):
        PlaceEnrichment(stop_id="node/1", status="unmatched", evidence="corroborated")
