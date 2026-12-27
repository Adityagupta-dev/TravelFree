from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import math
import os
import sqlite3

import pytest
from pydantic import ValidationError

from app.config import REPOSITORY_ROOT, enrichment_cache_path
from app.enrichment import PlaceEnrichment
from app.enrichment_cache import (
    EnrichmentCache, NEGATIVE_TTL, POSITIVE_TTL, fingerprint_place,
)
from app import enrichment_cache as cache_module
from app.places import OSMPlace

NOW = datetime(2026, 12, 27, 12, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    monkeypatch.delenv("TRAVELFREE_OSM_DATABASE", raising=False)
    monkeypatch.delenv("TRAVELFREE_ENRICHMENT_CACHE", raising=False)


@pytest.fixture
def place():
    return OSMPlace("way/123", "way", 123, "Example Fort", "historical_attraction",
                    18.0, 73.0, {"wikidata": "Q123"})


@pytest.fixture
def cache(tmp_path):
    result = EnrichmentCache(tmp_path / "cache.sqlite3")
    assert result.initialize()
    return result


def record(status="matched", evidence="corroborated"):
    data = {"stop_id": "way/123", "status": status}
    if status == "matched":
        data.update(entity_id="Q123", matched_by="osm_wikidata_tag", evidence=evidence)
        if evidence == "corroborated":
            data["facts"] = [{
                "kind": "description", "value": "A fort",
                "source": {"provider": "wikidata", "entity_id": "Q123",
                           "url": "https://www.wikidata.org/wiki/Q123", "retrieved_at": NOW},
            }]
    return PlaceEnrichment.model_validate(data)


def store(cache, fingerprint, result=None, **kwargs):
    return cache.store("wikidata", "way/123", fingerprint, result if result is not None else record(),
                       fetched_at=kwargs.get("fetched_at", NOW), definitive=kwargs.get("definitive", True))


def lookup(cache, fingerprint, now=NOW):
    return cache.lookup("wikidata", "way/123", fingerprint, now=now)


def edit_row(cache, sql, parameters=()):
    with sqlite3.connect(cache.path) as connection:
        connection.execute(sql, parameters)


def test_fingerprint_stability_and_identity_invalidation(place):
    fingerprint = fingerprint_place(place)
    assert len(fingerprint) == 64
    assert fingerprint_place(replace(place, latitude=18, longitude=73, tags={"other": "x", "wikidata": "Q123"})) == fingerprint
    for changed in (
        replace(place, stop_id="way/124"), replace(place, name="Other"),
        replace(place, category="tourist_attraction"), replace(place, latitude=18.000001),
        replace(place, longitude=73.000001), replace(place, tags={}),
        replace(place, tags={"wikidata": "Q456"}),
    ):
        assert fingerprint_place(changed) != fingerprint
    assert fingerprint_place(place, "1") != fingerprint_place(place, "2")
    assert fingerprint_place(replace(place, latitude=-0.0)) == fingerprint_place(replace(place, latitude=0))
    for invalid in (math.nan, math.inf, 91, True):
        with pytest.raises(ValueError):
            fingerprint_place(replace(place, latitude=invalid))


def test_round_trip_and_expiry_boundary(cache, place):
    key = fingerprint_place(place)
    assert lookup(cache, key).state == "miss"
    assert store(cache, key)
    hit = lookup(cache, key, NOW + POSITIVE_TTL - timedelta(microseconds=1))
    assert hit.state == "fresh" and hit.record == record()
    expired = lookup(cache, key, NOW + POSITIVE_TTL)
    assert expired.state == "expired" and expired.record is None
    assert lookup(cache, key, NOW - timedelta(seconds=1)).state == "miss"
    assert lookup(cache, fingerprint_place(replace(place, name="Other"))).state == "miss"
    assert cache.lookup("wikidata", "node/1", key, now=NOW).state == "miss"


def test_matching_policy_version_isolates_cached_entries(cache, place):
    old_key = fingerprint_place(place, "1")
    new_key = fingerprint_place(place, "2")
    assert fingerprint_place(place) == new_key
    assert store(cache, old_key, record("ambiguous"))
    assert lookup(cache, new_key).state == "miss"

    assert store(cache, new_key)
    assert lookup(cache, new_key).record == record()
    assert lookup(cache, old_key).record == record("ambiguous")


@pytest.mark.parametrize("result", [
    record("unmatched"), record("ambiguous", evidence="conflicting"), record(evidence="reference_only"),
])
def test_negative_and_reference_only_expire_after_24_hours(cache, place, result):
    key = fingerprint_place(place)
    assert store(cache, key, result)
    assert lookup(cache, key, NOW + NEGATIVE_TTL - timedelta(microseconds=1)).record == result
    assert lookup(cache, key, NOW + NEGATIVE_TTL).state == "expired"


def test_utc_normalization_and_upsert_keeps_newest(cache, place):
    key = fingerprint_place(place)
    offset = timezone(timedelta(hours=5, minutes=30))
    assert store(cache, key, fetched_at=NOW.astimezone(offset))
    assert not store(cache, key, record("unmatched"), fetched_at=NOW - timedelta(seconds=1))
    assert lookup(cache, key).record.status == "matched"
    with sqlite3.connect(cache.path) as connection:
        fetched, expires = connection.execute("SELECT fetched_at, expires_at FROM enrichment_cache").fetchone()
    assert fetched == "2026-12-27T12:00:00.000000Z"
    assert expires.endswith("Z")
    assert store(cache, key, record("unmatched"), fetched_at=NOW + timedelta(seconds=1))
    assert lookup(cache, key, NOW + timedelta(seconds=1)).record.status == "unmatched"


@pytest.mark.parametrize(("column", "value"), [
    ("fetched_at", "zzzz"), ("payload_json", "{"), ("expires_at", "invalid"),
])
def test_valid_write_replaces_corrupt_row_even_when_older(cache, place, column, value):
    key = fingerprint_place(place)
    assert store(cache, key)
    # Column names are fixed test parameters.
    edit_row(cache, f"UPDATE enrichment_cache SET {column} = ?", (value,))
    assert lookup(cache, key).state == "miss"
    earlier = NOW - timedelta(seconds=1)
    assert store(cache, key, record("unmatched"), fetched_at=earlier)
    assert lookup(cache, key).record.status == "unmatched"
    assert not store(cache, key, fetched_at=earlier - timedelta(seconds=1))


def test_store_reports_insert_update_and_ignored_write(cache, place):
    key = fingerprint_place(place)
    assert store(cache, key)
    assert store(cache, key, record("unmatched"), fetched_at=NOW + timedelta(seconds=1))
    assert not store(cache, key, fetched_at=NOW)
    assert lookup(cache, key, NOW + timedelta(seconds=1)).record.status == "unmatched"


def test_storage_rejects_invalid_input_and_evidence(cache, place):
    key = fingerprint_place(place)
    with pytest.raises(ValueError):
        store(cache, key, definitive=False)
    with pytest.raises(ValueError):
        store(cache, key, record("unavailable"))
    with pytest.raises(ValueError):
        store(cache, key, record().model_copy(update={"stop_id": "node/1"}))
    for evidence in ("reference_only", "conflicting", None):
        invalid = record().model_copy(update={"evidence": evidence})
        with pytest.raises(ValidationError):
            store(cache, key, invalid)
    with pytest.raises(ValueError):
        store(cache, key, fetched_at=datetime(2026, 1, 1))
    with pytest.raises(ValueError):
        lookup(cache, "bad fingerprint")
    with pytest.raises(ValueError):
        lookup(cache, key, datetime(2026, 1, 1))
    with pytest.raises(ValidationError):
        cache.lookup("wikipedia", "way/123", key, now=NOW)
    assert lookup(cache, key).state == "miss"


@pytest.mark.parametrize("damage", [
    "json", "evidence", "stop_id", "status", "version", "timestamp", "expiry", "extended_expiry", "unavailable",
])
def test_corrupt_rows_are_misses_and_preserved(cache, place, damage):
    key = fingerprint_place(place)
    assert store(cache, key)
    data = json.loads(record().model_dump_json())
    if damage == "json":
        edit_row(cache, "UPDATE enrichment_cache SET payload_json = ?", ("{",))
    elif damage in {"evidence", "stop_id", "unavailable"}:
        if damage == "evidence":
            data["evidence"] = "reference_only"
        elif damage == "stop_id":
            data["stop_id"] = "node/1"
        else:
            data = {"stop_id": "way/123", "status": "unavailable"}
            edit_row(cache, "UPDATE enrichment_cache SET status = 'ambiguous'")
        edit_row(cache, "UPDATE enrichment_cache SET payload_json = ?", (json.dumps(data),))
    elif damage == "status":
        edit_row(cache, "UPDATE enrichment_cache SET status = 'unmatched'")
    elif damage == "version":
        edit_row(cache, "UPDATE enrichment_cache SET schema_version = 999")
    elif damage == "timestamp":
        edit_row(cache, "UPDATE enrichment_cache SET fetched_at = '2026-12-27T12:00:00'")
    elif damage == "extended_expiry":
        edit_row(cache, "UPDATE enrichment_cache SET expires_at = '2030-12-27T12:00:00.000000Z'")
    else:
        edit_row(cache, "UPDATE enrichment_cache SET expires_at = fetched_at")
    assert lookup(cache, key).state == "miss"
    with sqlite3.connect(cache.path) as connection:
        assert connection.execute("SELECT count(*) FROM enrichment_cache").fetchone() == (1,)


def test_unsupported_database_version_is_not_recreated(cache, place):
    key = fingerprint_place(place)
    assert store(cache, key)
    edit_row(cache, "PRAGMA user_version = 999")
    assert not cache.initialize()
    assert lookup(cache, key).state == "miss"
    assert not store(cache, key)
    with sqlite3.connect(cache.path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone() == (999,)
        assert connection.execute("SELECT count(*) FROM enrichment_cache").fetchone() == (1,)


@pytest.mark.parametrize("key", [
    "PRIMARY KEY (stop_id, provider, input_fingerprint)",
    "UNIQUE (provider, stop_id, input_fingerprint)",
])
def test_malformed_version_one_key_is_not_recreated(tmp_path, key):
    path = tmp_path / "malformed.sqlite3"
    with sqlite3.connect(path) as connection:
        connection.execute(cache_module._SCHEMA.replace(
            "PRIMARY KEY (provider, stop_id, input_fingerprint)", key,
        ))
        connection.execute("PRAGMA user_version = 1")
    cache = EnrichmentCache(path)
    assert not cache.initialize()
    with sqlite3.connect(path) as connection:
        sql = connection.execute(
            "SELECT sql FROM sqlite_master WHERE name = 'enrichment_cache'"
        ).fetchone()[0]
        assert key in sql
        assert connection.execute("PRAGMA user_version").fetchone() == (1,)


def test_version_one_missing_table_is_rejected_without_recreation(tmp_path):
    path = tmp_path / "missing.sqlite3"
    with sqlite3.connect(path) as connection:
        connection.execute("PRAGMA user_version = 1")
    assert not EnrichmentCache(path).initialize()
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall() == []


@pytest.mark.parametrize("statement", ["SELEC invalid", "SELECT * FROM missing_table"])
def test_sql_errors_propagate(cache, place, monkeypatch, statement):
    key = fingerprint_place(place)
    monkeypatch.setattr(cache_module, "_SELECT_ROW", statement)
    with pytest.raises(sqlite3.OperationalError):
        lookup(cache, key)
    with pytest.raises(sqlite3.OperationalError):
        store(cache, key)


def test_sql_initialization_error_propagates(tmp_path, monkeypatch):
    monkeypatch.setattr(cache_module, "_SCHEMA", "CREATE TABL invalid")
    with pytest.raises(sqlite3.OperationalError):
        EnrichmentCache(tmp_path / "cache.sqlite3").initialize()


def test_database_lock_is_nonfatal(cache, place, monkeypatch):
    key = fingerprint_place(place)
    monkeypatch.setattr(cache_module, "SQLITE_TIMEOUT", 0.01)
    connection = sqlite3.connect(cache.path)
    try:
        connection.execute("BEGIN EXCLUSIVE")
        assert lookup(cache, key).state == "miss"
        assert not store(cache, key)
        assert not cache.initialize()
    finally:
        connection.rollback()
        connection.close()


def test_osm_path_and_existing_unrelated_database_protected(tmp_path, monkeypatch):
    osm = tmp_path / "osm.sqlite"
    with sqlite3.connect(osm) as connection:
        connection.execute("CREATE TABLE places (id INTEGER)")
    monkeypatch.setenv("TRAVELFREE_OSM_DATABASE", str(osm))
    with pytest.raises(ValueError, match="separate"):
        EnrichmentCache(osm.parent / "." / osm.name)
    monkeypatch.delenv("TRAVELFREE_OSM_DATABASE")
    assert not EnrichmentCache(osm).initialize()
    with sqlite3.connect(osm) as connection:
        assert connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall() == [("places",)]


def test_hard_link_to_osm_database_is_protected(tmp_path, monkeypatch):
    osm = tmp_path / "osm.sqlite"
    osm.touch()
    link = tmp_path / "linked.sqlite"
    try:
        os.link(osm, link)
    except OSError:
        pytest.skip("filesystem does not support hard links")
    monkeypatch.setenv("TRAVELFREE_OSM_DATABASE", str(osm))
    with pytest.raises(ValueError, match="separate"):
        EnrichmentCache(link)


def test_expected_database_failures_are_nonfatal(tmp_path, place, monkeypatch):
    path = tmp_path / "directory"
    path.mkdir()
    cache = EnrichmentCache(path)
    assert not cache.initialize()
    key = fingerprint_place(place)
    assert lookup(cache, key).state == "miss"
    assert not store(cache, key)
    def programming_error(*args, **kwargs):
        raise sqlite3.ProgrammingError("bug")
    monkeypatch.setattr(sqlite3, "connect", programming_error)
    with pytest.raises(sqlite3.ProgrammingError):
        lookup(cache, key)


def test_failed_transaction_preserves_existing_record(cache, place):
    key = fingerprint_place(place)
    assert store(cache, key)
    edit_row(cache, """CREATE TRIGGER reject_update BEFORE UPDATE ON enrichment_cache
        BEGIN SELECT RAISE(ABORT, 'test failure'); END""")
    with pytest.raises(sqlite3.IntegrityError):
        store(cache, key, record("unmatched"), fetched_at=NOW + timedelta(seconds=1))
    assert lookup(cache, key).record.status == "matched"


def test_configuration_and_explicit_initialization(tmp_path, monkeypatch):
    assert enrichment_cache_path() == REPOSITORY_ROOT / "backend/.cache/place_enrichment.sqlite3"
    monkeypatch.setenv("TRAVELFREE_ENRICHMENT_CACHE", str(tmp_path / "nested" / "cache.sqlite3"))
    cache = EnrichmentCache()
    assert cache.path == enrichment_cache_path()
    assert not cache.path.exists()
    assert not cache.path.parent.exists()
