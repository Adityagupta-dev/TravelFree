import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import sqlite3

import httpx
import pytest

from app.enrichment import PlaceEnrichment
from app.enrichment_cache import EnrichmentCache, fingerprint_place, POSITIVE_TTL
from app.places import OSMPlace
from app import place_enrichment_service as service


@pytest.fixture
def places():
    return [
        OSMPlace(f"way/{i}", "way", i, f"Fort {i}", "historical_attraction",
                 15.0, 73.0, {"wikidata": f"Q{100 + i}"})
        for i in (1, 2, 3)
    ]


@pytest.fixture
def cache(tmp_path, monkeypatch):
    monkeypatch.delenv("TRAVELFREE_OSM_DATABASE", raising=False)
    monkeypatch.setenv("TRAVELFREE_WIKIDATA_USER_AGENT", "TravelFree/0.1 (test@example.org)")
    instance = EnrichmentCache(tmp_path / "enrichment.sqlite3")
    assert instance.initialize()
    return instance


def now():
    return datetime.now(timezone.utc)


def matched(place):
    return PlaceEnrichment(
        stop_id=place.stop_id, status="matched", entity_id=place.tags["wikidata"],
        matched_by="osm_wikidata_tag", evidence="corroborated",
    )


def store(cache, place, record=None, when=None):
    return cache.store(
        "wikidata", place.stop_id, fingerprint_place(place),
        record if record is not None else matched(place),
        fetched_at=when or now(), definitive=True,
    )


def lookup(cache, place):
    return cache.lookup("wikidata", place.stop_id, fingerprint_place(place), now=now())


def response(request, places):
    qid = request.url.params["ids"]
    place = next(p for p in places if p.tags["wikidata"] == qid)
    return httpx.Response(200, json={"entities": {qid: {
        "id": qid, "type": "item",
        "labels": {"en": {"language": "en", "value": place.name}},
    }}})


@pytest.mark.asyncio
async def test_cache_hit_miss_expiry_and_client_ownership(cache, places):
    assert store(cache, places[0])
    assert store(cache, places[1], when=now() - POSITIVE_TTL - timedelta(seconds=1))
    calls = []

    def handler(request):
        calls.append(request.url.params["ids"])
        return response(request, places)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        results = await service.enrich_selected_places(places, client, cache=cache)
        assert calls == ["Q102", "Q103"]
        assert not client.is_closed
        assert set(results) == {p.stop_id for p in places}
        for place in places:
            assert results[place.stop_id].entity_id == place.tags["wikidata"]
            assert lookup(cache, place).state == "fresh"
        await service.enrich_selected_places(places, client, cache=cache)
        assert calls == ["Q102", "Q103"] and not client.is_closed
    assert client.is_closed


@pytest.mark.asyncio
async def test_definitive_negative_is_cached(cache, places):
    calls = []

    def handler(request):
        qid = request.url.params["ids"]
        calls.append(qid)
        return httpx.Response(200, json={"entities": {qid: {"id": qid, "missing": ""}}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        first = await service.enrich_selected_places(places[:1], client, cache=cache)
        second = await service.enrich_selected_places(places[:1], client, cache=cache)
    assert first == second
    assert first["way/1"].status == "unmatched"
    assert calls == ["Q101"]
    assert lookup(cache, places[0]).record.status == "unmatched"


@pytest.mark.asyncio
async def test_provider_failure_isolated_and_not_cached(cache, places):
    calls = []

    def handler(request):
        qid = request.url.params["ids"]
        calls.append(qid)
        return httpx.Response(404) if qid == "Q101" else response(request, places)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        results = await service.enrich_selected_places(places[:2], client, cache=cache)
    assert calls == ["Q101", "Q102"]
    assert results["way/1"].status == "unavailable"
    assert results["way/2"].entity_id == "Q102"
    assert lookup(cache, places[0]).state == "miss"
    assert lookup(cache, places[1]).state == "fresh"


@pytest.mark.asyncio
async def test_unavailable_result_is_not_stored(cache, places, monkeypatch):
    async def unavailable(self, place):
        return PlaceEnrichment(stop_id=place.stop_id, status="unavailable")

    monkeypatch.setattr(service.WikidataHttpAdapter, "fetch", unavailable)
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: pytest.fail("HTTP"))) as client:
        result = await service.enrich_selected_places(places[:1], client, cache=cache)
    assert result["way/1"].status == "unavailable"
    assert lookup(cache, places[0]).state == "miss"


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["initialize", "lookup", "store"])
@pytest.mark.parametrize("failure", ["io", "sqlite"])
async def test_cache_storage_failure_allows_retrieval(cache, places, monkeypatch, method, failure):
    def fail(*args, **kwargs):
        if failure == "io":
            raise OSError("storage unavailable")
        exc = sqlite3.OperationalError("database is locked")
        exc.sqlite_errorcode = sqlite3.SQLITE_BUSY
        raise exc

    monkeypatch.setattr(cache, method, fail)
    calls = []

    def handler(request):
        calls.append(request.url.params["ids"])
        return response(request, places)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await service.enrich_selected_places(places[:1], client, cache=cache)
    assert calls == ["Q101"]
    assert result["way/1"].entity_id == "Q101"


@pytest.mark.asyncio
async def test_conflicting_database_path_propagates(tmp_path, places, monkeypatch):
    path = tmp_path / "osm.sqlite3"
    monkeypatch.setenv("TRAVELFREE_OSM_DATABASE", str(path))
    monkeypatch.setenv("TRAVELFREE_ENRICHMENT_CACHE", str(path))
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: pytest.fail("HTTP"))) as client:
        with pytest.raises(ValueError, match="separate"):
            await service.enrich_selected_places(places, client)
    assert not path.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("agent", [None, "invalid"])
async def test_invalid_agent_allows_hits_and_marks_misses_unavailable(cache, places, monkeypatch, agent):
    assert store(cache, places[1])
    if agent is None:
        monkeypatch.delenv("TRAVELFREE_WIKIDATA_USER_AGENT", raising=False)
    else:
        monkeypatch.setenv("TRAVELFREE_WIKIDATA_USER_AGENT", agent)
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: pytest.fail("HTTP"))) as client:
        results = await service.enrich_selected_places(places, client, cache=cache)
    assert results["way/1"].status == results["way/3"].status == "unavailable"
    assert results["way/2"].entity_id == "Q102"
    assert lookup(cache, places[0]).state == lookup(cache, places[2]).state == "miss"


@pytest.mark.asyncio
async def test_invalid_qids_skipped_and_duplicate_ids_rejected(cache, places):
    invalid = [replace(places[0], tags={}), replace(places[1], tags={"wikidata": "Q0"})]
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: pytest.fail("HTTP"))) as client:
        assert await service.enrich_selected_places(invalid, client, cache=cache) == {}
        with pytest.raises(ValueError, match="unique stop IDs"):
            await service.enrich_selected_places([places[0], places[0]], client, cache=cache)
        with pytest.raises(ValueError, match="unique stop IDs"):
            await service.enrich_selected_places([places[0], invalid[0]], client, cache=cache)


@pytest.mark.asyncio
async def test_cancellation_propagates(cache, places):
    started = asyncio.Event()

    async def handler(request):
        started.set()
        await asyncio.Event().wait()

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        task = asyncio.create_task(service.enrich_selected_places(places, client, cache=cache))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not client.is_closed
    assert lookup(cache, places[0]).state == "miss"


@pytest.mark.asyncio
async def test_programming_errors_propagate(cache, places, monkeypatch):
    def sql_error(*args, **kwargs):
        raise sqlite3.OperationalError("syntax error")

    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: pytest.fail("HTTP"))) as client:
        monkeypatch.setattr(cache, "lookup", sql_error)
        with pytest.raises(sqlite3.OperationalError):
            await service.enrich_selected_places(places, client, cache=cache)
        monkeypatch.undo()

    def broken_adapter(*args, **kwargs):
        raise ValueError("unrelated programming error")

    monkeypatch.setattr(service, "WikidataHttpAdapter", broken_adapter)
    monkeypatch.setattr(service, "wikidata_user_agent", lambda: "valid-agent")
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: pytest.fail("HTTP"))) as client:
        with pytest.raises(ValueError, match="unrelated"):
            await service.enrich_selected_places(places, client, cache=cache)


@pytest.mark.asyncio
async def test_inputs_are_not_mutated_and_qids_are_snapshotted(cache, places):
    original_tags = [dict(p.tags) for p in places]

    def handler(request):
        return response(request, places)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await service.enrich_selected_places(places, client, cache=cache)
    assert [p.tags for p in places] == original_tags

    # A caller can change the original mutable tags while retrieval is in flight.
    changed = False

    def mutate_caller_input(request):
        nonlocal changed
        if not changed:
            places[1].tags["wikidata"] = "Q999"
            changed = True
        qid = request.url.params["ids"]
        index = {"Q101": 0, "Q102": 1}[qid]
        return httpx.Response(200, json={"entities": {qid: {
            "id": qid, "type": "item",
            "labels": {"en": {"language": "en", "value": places[index].name}},
        }}})

    # Force misses using a different cache.
    other_cache = EnrichmentCache(cache.path.with_name("other.sqlite3"))
    async with httpx.AsyncClient(transport=httpx.MockTransport(mutate_caller_input)) as client:
        results = await service.enrich_selected_places(places[:2], client, cache=other_cache)
    assert results["way/2"].entity_id == "Q102"
    assert places[1].tags["wikidata"] == "Q999"


def described_response(request, place):
    qid = request.url.params["ids"]
    return httpx.Response(200, json={"entities": {qid: {
        "id": qid, "type": "item", "lastrevid": 456,
        "labels": {"en": {"language": "en", "value": place.name}},
        "descriptions": {"en": {"language": "en", "value": "A historic fort"}},
    }}})


@pytest.mark.asyncio
async def test_fact_provenance_survives_cache_round_trip(cache, places):
    place = places[0]
    calls = []

    def handler(request):
        calls.append(request.url.params["ids"])
        return described_response(request, place)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        fresh = (await service.enrich_selected_places([place], client, cache=cache))[place.stop_id]
        assert fresh.status == "matched" and fresh.evidence == "corroborated"
        assert len(fresh.facts) == 1
        fact = fresh.facts[0]
        assert (fact.kind, fact.value) == ("description", "A historic fort")
        assert fact.source.entity_id == place.tags["wikidata"]
        assert str(fact.source.url) == f"https://www.wikidata.org/wiki/{place.tags['wikidata']}"
        assert fact.source.retrieved_at.utcoffset() == timedelta(0)
        assert fact.source.revision_id == "456"

        cached = (await service.enrich_selected_places([place], client, cache=cache))[place.stop_id]

    assert calls == [place.tags["wikidata"]]
    assert cached == fresh
    assert cached.facts[0].source == fact.source


@pytest.mark.asyncio
async def test_mismatched_cached_entity_is_replaced_with_correct_facts(cache, places):
    place = places[0]
    wrong = PlaceEnrichment(
        stop_id=place.stop_id, status="matched", entity_id="Q999",
        matched_by="osm_wikidata_tag", evidence="corroborated",
    )
    assert store(cache, place, wrong)
    assert lookup(cache, place).record.entity_id == "Q999"
    calls = []

    def handler(request):
        calls.append(request.url.params["ids"])
        return described_response(request, place)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = (await service.enrich_selected_places([place], client, cache=cache))[place.stop_id]

    assert calls == [place.tags["wikidata"]]
    assert result.entity_id == place.tags["wikidata"]
    assert len(result.facts) == 1
    assert result.facts[0].source.entity_id == place.tags["wikidata"]
    assert result.facts[0].value == "A historic fort"
    assert lookup(cache, place).record == result


@pytest.mark.asyncio
async def test_ambiguous_negative_survives_cache_round_trip(cache, places):
    place = places[0]
    calls = []

    def handler(request):
        qid = request.url.params["ids"]
        calls.append(qid)
        return httpx.Response(200, json={"entities": {qid: {
            "id": qid, "type": "item",
            "labels": {"en": {"language": "en", "value": place.name}},
            "claims": {"P31": [{
                "rank": "normal",
                "mainsnak": {
                    "property": "P31", "snaktype": "value", "datatype": "wikibase-item",
                    "datavalue": {"type": "wikibase-entityid", "value": {
                        "entity-type": "item", "id": "Q23413", "numeric-id": 23413,
                    }},
                },
            }]},
        }}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        first = (await service.enrich_selected_places([place], client, cache=cache))[place.stop_id]
        second = (await service.enrich_selected_places([place], client, cache=cache))[place.stop_id]

    assert first.status == "ambiguous" and not first.facts
    assert second == first
    assert calls == [place.tags["wikidata"]]
    assert lookup(cache, place).record == first
