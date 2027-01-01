from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
import json
import sqlite3
from threading import Barrier

import pytest
from pydantic import ValidationError

from app import explanation_store as storage
from app.enrichment import PlaceEnrichment
from app.explanation_store import (
    ExplanationInputs, ExplanationStore, ExplanationStoreUnavailable, StoredTripExplanationContext,
)
from app.places import OSMPlace
from app.schemas import (
    TripExplanationRequest, TripExplanationResponse, TripExplanationResult, TripPlanRequest, TripPlanResponse,
)

NOW = datetime(2026, 12, 28, 12, tzinfo=timezone.utc)
HOUR = timedelta(hours=1)
RESULT = {"summary": "A coastal drive."}


@pytest.fixture
def store(monkeypatch, tmp_path):
    monkeypatch.setenv("TRAVELFREE_EXPLANATION_CACHE", str(tmp_path / "db" / "contexts.db"))
    db = ExplanationStore()
    assert not db.path.exists()
    assert db.initialize()
    return db


@pytest.fixture
def plan():
    request = TripPlanRequest(
        origin=" Mumbai ", destination="Panaji",
        vehicle={"mileage_kmpl": 15, "tank_capacity_l": 45, "current_fuel_l": 20},
    )
    places = (
        OSMPlace("node/1", "node", 1, "Cafe", "cafe", 15.5, 73.9, {}),
        OSMPlace("way/2", "way", 2, "Fort", "historical_attraction", 15.6, 73.8,
                 {"wikidata": "Q123", "historic": "fort", "other": "discard this"}),
        OSMPlace("node/3", "node", 3, "Unselected", "restaurant", 15.7, 73.9, {}),
    )
    stops = [
        dict(stop_id=p.stop_id, name=p.name, category=p.category, latitude=p.latitude,
             longitude=p.longitude, sequence=i, route_progress_km=i * 10,
             detour_distance_km=-0.1, detour_duration_seconds=-15,
             metadata={"historic": "fort"} if i == 1 else {})
        for i, p in enumerate(reversed(places[:2]), 1)
    ]
    fuel = dict(
        station=dict(stop_id="node/4", name="Station", category="fuel", latitude=16, longitude=74),
        stop_kind="required", route_progress_km=30, detour_distance_km=-0.25,
        detour_duration_seconds=45, fuel_on_arrival_l=7.123456,
        refill_assumption="Refill to capacity.", reason="Availability unconfirmed.",
    )
    response = TripPlanResponse(
        route=dict(distance_km=500, duration_minutes=520, geometry={"type": "LineString"}),
        itinerary=dict(summary="Two stops", stops=stops), places_discovery_status="available",
        fuel_analysis=dict(safe_range_km=200, estimated_fuel_required_l=33.3,
                           additional_fuel_required_l=20, recommended_stops=[fuel],
                           warnings=["Reserve warning"]),
        warnings=["Availability unconfirmed."], ai_explanation=RESULT,
    )
    return request, response, places


@pytest.fixture
def context(plan):
    return StoredTripExplanationContext.from_plan(*plan)


def test_round_trip_and_reference_privacy(store, context, plan):
    request, response, places = plan
    reference = store.store(context, now=NOW.astimezone(timezone(timedelta(hours=5, minutes=30))))
    assert TripExplanationRequest(explanation_context_id=reference)
    assert len(reference) == 43
    with closing(sqlite3.connect(store.path)) as db:
        digest, version, payload, created, expires = db.execute("SELECT * FROM trip_contexts").fetchone()
    assert digest == hashlib.sha256(reference.encode("ascii")).hexdigest()
    assert version == 1
    assert created == "2026-12-28T12:00:00.000000Z" and expires == "2026-12-28T13:00:00.000000Z"
    for excluded in (reference, "geometry", "Unselected", "discard this", "ai_explanation", "place_enrichments"):
        assert excluded not in payload
    reopened = ExplanationStore(store.path)
    assert reopened.initialize()
    restored = reopened.lookup(reference, now=NOW)
    assert restored == context
    assert restored.origin == request.origin == "Mumbai" and restored.destination == "Panaji"
    assert restored.itinerary == response.itinerary
    assert restored.fuel_stops == response.fuel_analysis.recommended_stops
    assert restored.planning_warnings == [*response.warnings, *response.fuel_analysis.warnings]
    assert restored.selected_places[0].to_osm_place().tags == {"wikidata": "Q123"}
    assert restored.selected_places[1].to_osm_place() == places[0]
    assert store.store(context, now=NOW) != reference


def test_snapshot_is_detached_from_plan(context, plan):
    _, response, places = plan
    response.itinerary.stops[0].metadata.clear()
    response.fuel_analysis.recommended_stops[0].fuel_on_arrival_l = 0
    places[1].tags.clear()
    assert context.itinerary.stops[0].metadata == {"historic": "fort"}
    assert context.fuel_stops[0].fuel_on_arrival_l == 7.123456
    assert context.selected_places[0].wikidata_id == "Q123"


def test_missing_or_invalid_qid_does_not_invent_identity(plan):
    plan[2][1].tags["wikidata"] = "bad"
    context = StoredTripExplanationContext.from_plan(*plan)
    assert all(place.to_osm_place().tags == {} for place in context.selected_places)


def test_missing_original_rejected(plan):
    with pytest.raises(ValueError, match="Missing original"):
        StoredTripExplanationContext.from_plan(plan[0], plan[1], ())


def test_empty_plan_and_optional_recommendation(plan, store):
    response = plan[1]
    response.itinerary.stops.clear()
    response.fuel_analysis.recommended_stops[0].stop_kind = "optional"
    snapshot = StoredTripExplanationContext.from_plan(*plan)
    assert snapshot.selected_places == []
    assert store.lookup(store.store(snapshot, now=NOW), now=NOW).fuel_stops[0].stop_kind == "optional"


@pytest.mark.parametrize("path,value", [
    (("origin",), " "), (("route_distance_km",), float("inf")),
    (("route_duration_minutes",), True), (("schema_version",), 2),
    (("place_enrichments",), {}), (("selected_places", 0, "wikidata_id"), "Q0"),
    (("selected_places", 0, "osm_id"), 3), (("selected_places", 0, "name"), "Other"),
    (("selected_places", 0, "latitude"), 15.61), (("selected_places", 0, "longitude"), 181),
    (("selected_places", 0, "category"), "cafe"), (("selected_places",), []),
    (("itinerary", "stops", 1, "sequence"), 1), (("itinerary", "stops", 1, "sequence"), 3),
    (("itinerary", "stops", 1, "route_progress_km"), 5),
    (("itinerary", "stops", 0, "detour_distance_km"), float("nan")),
    (("fuel_stops", 0, "station", "category"), "cafe"),
    (("fuel_stops", 0, "station", "stop_id"), "way/2"),
    (("fuel_stops", 0, "fuel_on_arrival_l"), -1),
])
def test_invalid_snapshot(context, path, value):
    data = context.model_dump()
    target = data
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    with pytest.raises(ValidationError):
        StoredTripExplanationContext.model_validate(data)


@pytest.mark.parametrize("duplicate", ["itinerary", "fuel"])
def test_duplicate_ids_rejected_on_store(store, context, duplicate):
    if duplicate == "itinerary":
        context.itinerary.stops[1] = context.itinerary.stops[0].model_copy(update={"sequence": 2})
        context.selected_places[1] = context.selected_places[0]
    else:
        context.fuel_stops.append(context.fuel_stops[0])
    with pytest.raises(ValidationError):
        store.store(context, now=NOW)


def test_expiry_and_cleanup(store, context):
    first = store.store(context, now=NOW)
    second = store.store(context, now=NOW + timedelta(seconds=1))
    assert store.lookup("a" * 43, now=NOW) is None
    assert store.lookup(first, now=NOW - timedelta(seconds=1)) is None
    assert store.lookup(first, now=NOW + HOUR - timedelta(microseconds=1)) == context
    assert store.lookup(first, now=NOW + HOUR) is None
    assert store.cleanup_expired(now=NOW + HOUR) == 1
    assert store.lookup(second, now=NOW + HOUR) == context
    store.store(context, now=NOW + 2 * HOUR)
    assert store.cleanup_expired(now=NOW + 2 * HOUR) == 0


def test_naive_clock_rejected(store, context):
    with pytest.raises(ValueError):
        store.store(context, now=NOW.replace(tzinfo=None))


@pytest.mark.parametrize("column,value", [
    ("context_json", "{"), ("context_json", "{}"), ("schema_version", 99),
    ("created_at", "invalid"), ("expires_at", "2026-12-28T14:00:00.000000Z"),
])
def test_bad_rows_are_misses_without_deletion(store, context, column, value):
    ref = store.store(context, now=NOW)
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute(f"UPDATE trip_contexts SET {column} = ?", (value,))
    assert store.lookup(ref, now=NOW) is None
    with closing(sqlite3.connect(store.path)) as db:
        assert db.execute("SELECT count(*) FROM trip_contexts").fetchone() == (1,)


def test_nested_untrusted_data_rejected(store, context):
    ref = store.store(context, now=NOW)
    payload = context.model_dump()
    payload["itinerary"]["stops"][0]["facts"] = ["invented"]
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute("UPDATE trip_contexts SET context_json = ?", (json.dumps(payload),))
    assert store.lookup(ref, now=NOW) is None


def test_invalid_utf8_only_invalidates_damaged_row(store, context):
    damaged = store.store(context, now=NOW)
    intact = store.store(context, now=NOW)
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute("UPDATE trip_contexts SET context_json = CAST(X'FF' AS TEXT) WHERE context_id_hash = ?",
                   (hashlib.sha256(damaged.encode()).hexdigest(),))
    assert store.lookup(damaged, now=NOW) is None
    assert store.lookup(intact, now=NOW) == context


@pytest.mark.parametrize("version", [0, 1, 99])
def test_incompatible_database_preserved(tmp_path, version):
    path = tmp_path / "existing.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE trip_contexts(context_id_hash TEXT)")
        db.execute("INSERT INTO trip_contexts VALUES ('keep')")
        db.execute(f"PRAGMA user_version = {version}")
    store = ExplanationStore(path)
    assert not store.initialize()
    with pytest.raises(ExplanationStoreUnavailable):
        store.lookup("a" * 43, now=NOW)
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT * FROM trip_contexts").fetchall() == [("keep",)]


def test_corrupt_database_preserved(tmp_path):
    path = tmp_path / "broken.db"
    path.write_bytes(b"not a database")
    assert not ExplanationStore(path).initialize()
    assert path.read_bytes() == b"not a database"


def test_requires_initialization(tmp_path, context):
    store = ExplanationStore(tmp_path / "missing.db")
    with pytest.raises(ExplanationStoreUnavailable):
        store.store(context, now=NOW)
    assert not store.path.exists()


@pytest.mark.parametrize("name", ["TRAVELFREE_ENRICHMENT_CACHE", "TRAVELFREE_OSM_DATABASE"])
def test_conflicting_paths_rejected(tmp_path, monkeypatch, name):
    path = tmp_path / "protected.db"
    monkeypatch.setenv(name, str(path))
    with pytest.raises(ValueError):
        ExplanationStore(path)
    assert not path.exists()


@pytest.fixture
def clock(monkeypatch):
    now = [NOW]
    monkeypatch.setattr(storage, "_now", lambda: now[0])
    monkeypatch.setenv("TRAVELFREE_AI_DAILY_BUDGET", "10")
    return now


@pytest.fixture
def inputs(context, clock):
    return ExplanationInputs.from_snapshot(context)


@pytest.fixture
def explanation():
    return TripExplanationResult(
        summary="A coastal drive.",
        stop_explanations=[{"stop_id": "way/2", "explanation": "Visit the fort."}],
        referenced_stop_ids=["way/2"],
    )


def attempts(store):
    with closing(sqlite3.connect(store.path)) as db:
        return dict(db.execute("SELECT budget_day, attempts FROM daily_generation_budget"))


def publish(store, inputs, result):
    decision = store.reserve_generation(inputs)
    assert decision.status == "reserved"
    assert store.store_explanation(inputs, decision.lease, result)


def race(store, requests):
    barrier = Barrier(len(requests))

    def reserve(item):
        worker = ExplanationStore(store.path)
        barrier.wait(timeout=10)
        return worker.reserve_generation(item)

    with ThreadPoolExecutor(max_workers=len(requests)) as pool:
        return list(pool.map(reserve, requests))


def test_distinct_concurrent_reservations_cannot_overspend(store, context, clock, monkeypatch):
    monkeypatch.setenv("TRAVELFREE_AI_DAILY_BUDGET", "3")
    requests = [
        ExplanationInputs.from_snapshot(context.model_copy(update={"destination": f"Town {i}"}))
        for i in range(8)
    ]
    decisions = race(store, requests)
    assert sum(d.status == "reserved" for d in decisions) == 3
    assert sum(d.status == "exhausted" for d in decisions) == 5
    assert attempts(store) == {"2026-12-28": 3}


def test_concurrent_same_fingerprint_has_one_owner(store, inputs):
    decisions = race(store, [inputs] * 8)
    assert sum(d.status == "reserved" for d in decisions) == 1
    assert sum(d.status == "in_progress" for d in decisions) == 7
    assert attempts(store) == {"2026-12-28": 1}


def test_expired_owner_cannot_publish_or_release_successor(store, inputs, clock, explanation):
    first = store.reserve_generation(inputs).lease
    clock[0] = first.expires_at - timedelta(microseconds=1)
    assert store.reserve_generation(inputs).status == "in_progress"
    clock[0] = first.expires_at
    assert not store.store_explanation(inputs, first, explanation)
    second = store.reserve_generation(inputs).lease
    assert second.owner != first.owner
    assert not store.release_lease(first)
    assert not store.store_explanation(inputs, first, explanation)
    assert store.store_explanation(inputs, second, explanation)
    assert not store.release_lease(second)
    assert attempts(store) == {"2026-12-28": 2}


def test_failed_attempts_stay_charged_until_utc_midnight(store, inputs, clock, monkeypatch):
    monkeypatch.setenv("TRAVELFREE_AI_DAILY_BUDGET", "2")
    for error in (TimeoutError, ConnectionError):
        lease = store.reserve_generation(inputs).lease
        with pytest.raises(error):
            try:
                raise error()
            finally:
                assert store.release_lease(lease)
    reopened = ExplanationStore(store.path)
    assert reopened.initialize()
    clock[0] = datetime(2026, 12, 29, 5, 29, 59, tzinfo=timezone(timedelta(hours=5, minutes=30)))
    assert reopened.reserve_generation(inputs).status == "exhausted"
    assert reopened.lookup_explanation(inputs) is None
    clock[0] += timedelta(seconds=1)
    assert reopened.reserve_generation(inputs).status == "reserved"
    assert attempts(store) == {"2026-12-28": 2, "2026-12-29": 1}


def test_cache_recheck_and_zero_budget(store, inputs, context, explanation, monkeypatch):
    assert store.lookup_explanation(inputs) is None
    publish(store, inputs, explanation)
    monkeypatch.setenv("TRAVELFREE_AI_DAILY_BUDGET", "0")
    reopened = ExplanationStore(store.path)
    assert reopened.lookup_explanation(inputs) == explanation
    decision = reopened.reserve_generation(ExplanationInputs.from_snapshot(context))
    assert decision.status == "cached" and decision.result == explanation and decision.lease is None
    context.destination = "Changed"
    assert reopened.reserve_generation(ExplanationInputs.from_snapshot(context)).status == "exhausted"
    assert attempts(store) == {"2026-12-28": 1}


def test_cache_expiry_boundary(store, inputs, clock, explanation):
    publish(store, inputs, explanation)
    clock[0] = NOW - timedelta(seconds=1)
    assert store.lookup_explanation(inputs) is None
    clock[0] = NOW + 24 * HOUR - timedelta(microseconds=1)
    assert store.lookup_explanation(inputs) == explanation
    clock[0] += timedelta(microseconds=1)
    assert store.lookup_explanation(inputs) is None
    assert store.reserve_generation(inputs).status == "reserved"


@pytest.mark.parametrize("field,value", [
    ("summary", " "), ("summary", "Drive 18 km"),
    ("referenced_stop_ids", []),
    ("stop_explanations", [{"stop_id": "node/99", "explanation": "Unknown."}]),
    ("stop_explanations", [{"stop_id": "way/2", "explanation": "Visit."}] * 2),
])
def test_invalid_result_never_cached(store, inputs, explanation, field, value):
    lease = store.reserve_generation(inputs).lease
    result = TripExplanationResult.model_validate({**explanation.model_dump(), field: value})
    with pytest.raises(ValueError):
        store.store_explanation(inputs, lease, result)
    assert store.lookup_explanation(inputs) is None
    assert store.release_lease(lease)
    assert attempts(store) == {"2026-12-28": 1}


@pytest.mark.parametrize("column,value", [
    ("result_json", "{"), ("result_json", "{}"),
    ("result_json", '{"summary":"Drive 10 km"}'),
    ("result_json", '{"summary":"Trip","referenced_stop_ids":["node/9"]}'),
    ("created_at", "broken"), ("expires_at", "2030-12-29T12:00:00.000000Z"),
    ("schema_version", 99),
])
def test_corrupt_cache_misses_and_can_be_replaced(store, inputs, explanation, column, value):
    publish(store, inputs, explanation)
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute(f"UPDATE explanation_cache SET {column} = ?", (value,))
    assert store.lookup_explanation(inputs) is None
    publish(store, inputs, explanation)
    assert store.lookup_explanation(inputs) == explanation


def test_fingerprint_and_lease_binding(context, inputs, store, explanation):
    context.itinerary.stops[0].metadata.update({"tourism": "attraction"})
    changed = ExplanationInputs.from_snapshot(context)
    assert changed.fingerprint != inputs.fingerprint
    metadata = context.itinerary.stops[0].metadata
    context.itinerary.stops[0].metadata = dict(reversed(list(metadata.items())))
    assert changed.fingerprint == ExplanationInputs.from_snapshot(context).fingerprint
    context.fuel_stops[0].reason = "Updated availability"
    assert changed.fingerprint != ExplanationInputs.from_snapshot(context).fingerprint
    lease = store.reserve_generation(inputs).lease
    with pytest.raises(ValueError, match="Lease"):
        store.store_explanation(changed, lease, explanation)
    assert inputs.graph_context().fuel_stops[0].reason == "Availability unconfirmed."


@pytest.mark.parametrize("setting", [
    "EXPLANATION_PROMPT_VERSION", "MATCHING_POLICY_VERSION", "EXPLANATION_VERSION",
])
def test_version_change_invalidates_fingerprint(context, inputs, setting, monkeypatch):
    monkeypatch.setattr(storage, setting, "different")
    assert ExplanationInputs.from_snapshot(context).fingerprint != inputs.fingerprint


@pytest.mark.parametrize("field,value", [
    ("places_discovery_status", "unavailable"), ("fuel_plan_status", "partial"),
    ("itinerary_status", "selected"), ("validation_status", "repaired"),
    ("combined_route_status", "incomplete"),
])
def test_each_outcome_changes_fingerprint(context, inputs, field, value):
    changed = context.model_copy(update={field: value})
    assert ExplanationInputs.from_snapshot(changed).fingerprint != inputs.fingerprint


def test_model_changes_fingerprint(context, inputs, monkeypatch):
    monkeypatch.setenv("OPENROUTER_MODEL", "nvidia/test-model:free")
    assert ExplanationInputs.from_snapshot(context).fingerprint != inputs.fingerprint


def test_enrichment_provenance_and_freshness(context, inputs, clock, store, explanation):
    record = PlaceEnrichment.model_validate({
        "stop_id": "way/2", "status": "matched", "matched_by": "osm_wikidata_tag",
        "evidence": "corroborated", "entity_id": "Q123",
        "facts": [{"kind": "description", "value": "A fort", "source": {
            "provider": "wikidata", "entity_id": "Q123", "url": "https://www.wikidata.org/wiki/Q123",
            "retrieved_at": NOW - storage.POSITIVE_TTL + HOUR, "revision_id": "123",
        }}],
    })
    enriched = ExplanationInputs.from_snapshot(context, {"way/2": record})
    assert enriched.fingerprint != inputs.fingerprint
    record.facts[0].source.revision_id = "124"
    assert enriched.fingerprint != ExplanationInputs.from_snapshot(context, {"way/2": record}).fingerprint
    publish(store, enriched, explanation)
    assert store.lookup_explanation(enriched) == explanation
    assert store.lookup_explanation(inputs) is None
    clock[0] += HOUR
    assert store.lookup_explanation(enriched) is None
    context.selected_places[0].wikidata_id = "Q321"
    with pytest.raises(ValueError, match="Wikidata"):
        ExplanationInputs.from_snapshot(context, {"way/2": record})


def test_temporary_enrichment_failure_skips_cache(store, context, clock, explanation):
    inputs = ExplanationInputs.from_snapshot(context, {
        "way/2": PlaceEnrichment(stop_id="way/2", status="unavailable"),
    })
    lease = store.reserve_generation(inputs).lease
    assert not store.store_explanation(inputs, lease, explanation)
    assert store.lookup_explanation(inputs) is None
    assert attempts(store) == {"2026-12-28": 1}


def test_missing_budget_table_fails_closed_even_after_reopen(store, inputs):
    with closing(sqlite3.connect(store.path)) as db:
        db.execute("DROP TABLE daily_generation_budget")
    assert not store.initialize()
    with pytest.raises(ExplanationStoreUnavailable):
        store.reserve_generation(inputs)


def test_locked_database_cannot_authorize_attempt(store, inputs, monkeypatch):
    monkeypatch.setattr(storage, "SQLITE_TIMEOUT", 0.01)
    with closing(sqlite3.connect(store.path)) as db:
        db.execute("BEGIN IMMEDIATE")
        with pytest.raises(ExplanationStoreUnavailable):
            store.reserve_generation(inputs)
    assert attempts(store) == {}


def test_lease_write_failure_rolls_back_debit(store, inputs):
    with closing(sqlite3.connect(store.path)) as db:
        db.execute("CREATE TRIGGER reject_lease BEFORE INSERT ON generation_leases "
                   "BEGIN SELECT RAISE(ABORT, 'lease failed'); END")
    with pytest.raises(sqlite3.IntegrityError):
        store.reserve_generation(inputs)
    assert attempts(store) == {}


def test_upgrade_from_4a_preserves_context(tmp_path, context):
    store = ExplanationStore(tmp_path / "old.db")
    ref = "a" * 43
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute(storage._SCHEMA)
        db.execute("PRAGMA user_version = 1")
        db.execute("INSERT INTO trip_contexts VALUES (?, ?, ?, ?, ?)", (
            hashlib.sha256(ref.encode()).hexdigest(), 1, context.model_dump_json(),
            storage._timestamp(NOW), storage._timestamp(NOW + HOUR),
        ))
    assert store.initialize()
    assert store.lookup(ref, now=NOW) == context
    assert attempts(store) == {}
