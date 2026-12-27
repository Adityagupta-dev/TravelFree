"""Standalone SQLite storage for validated place enrichment."""

from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import re
import sqlite3
from typing import Literal

from pydantic import TypeAdapter, ValidationError

from app.config import enrichment_cache_path
from app.enrichment import EnrichmentProvider, PlaceEnrichment, ShortText
from app.places import OSMPlace
from app.schemas import PlaceCategory

logger = logging.getLogger(__name__)
DATABASE_VERSION = 1
PAYLOAD_VERSION = 1
MATCHING_POLICY_VERSION = "2"
POSITIVE_TTL = timedelta(days=7)
NEGATIVE_TTL = timedelta(hours=24)
SQLITE_TIMEOUT = 2.0
_PROVIDER = TypeAdapter(EnrichmentProvider)
_TEXT = TypeAdapter(ShortText)
_CATEGORY = TypeAdapter(PlaceCategory)

_SCHEMA = """
CREATE TABLE enrichment_cache (
    provider TEXT NOT NULL,
    stop_id TEXT NOT NULL,
    input_fingerprint TEXT NOT NULL,
    schema_version INTEGER NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('matched', 'unmatched', 'ambiguous')),
    payload_json TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    PRIMARY KEY (provider, stop_id, input_fingerprint)
)
"""


def _text(value: str) -> str:
    cleaned = _TEXT.validate_python(value, strict=True)
    if cleaned != value:
        raise ValueError("cache key text must not have surrounding whitespace")
    return cleaned


def _coordinate(value: float, limit: int) -> float:
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not -limit <= value <= limit or not math.isfinite(value)):
        raise ValueError("invalid coordinate")
    return float(value) or 0.0


def fingerprint_place(
    place: OSMPlace, matching_policy_version: str = MATCHING_POLICY_VERSION,
) -> str:
    """Hash exactly the inputs used by identity validation, without rounding."""
    if place.name is not None and not isinstance(place.name, str):
        raise ValueError("invalid place name")
    reference = place.tags.get("wikidata")
    if reference is not None and not isinstance(reference, str):
        raise ValueError("invalid Wikidata tag")
    inputs = {
        "stop_id": _text(place.stop_id),
        "name": place.name,
        "category": _CATEGORY.validate_python(place.category, strict=True),
        "latitude": _coordinate(place.latitude, 90),
        "longitude": _coordinate(place.longitude, 180),
        "wikidata_id": reference,
        "matching_policy_version": _text(matching_policy_version),
    }
    canonical = json.dumps(inputs, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _utc(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timestamp must be timezone-aware")
    return value.astimezone(timezone.utc)


def _timestamp(value: datetime) -> str:
    return _utc(value).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _parse_timestamp(value: str) -> datetime:
    if not isinstance(value, str) or not value.endswith("Z"):
        raise ValueError("invalid UTC timestamp")
    parsed = _utc(datetime.fromisoformat(value[:-1] + "+00:00"))
    if _timestamp(parsed) != value:
        raise ValueError("noncanonical UTC timestamp")
    return parsed


def _key(provider: str, stop_id: str, fingerprint: str) -> tuple[str, str, str]:
    provider = _PROVIDER.validate_python(provider, strict=True)
    stop_id = _text(stop_id)
    if not isinstance(fingerprint, str) or re.fullmatch(r"[0-9a-f]{64}", fingerprint) is None:
        raise ValueError("invalid SHA-256 fingerprint")
    return provider, stop_id, fingerprint


def _ttl(record: PlaceEnrichment) -> timedelta:
    return POSITIVE_TTL if record.status == "matched" and record.evidence == "corroborated" else NEGATIVE_TTL


@dataclass(frozen=True)
class CacheLookup:
    state: Literal["fresh", "expired", "miss"]
    record: PlaceEnrichment | None = None


class _UnsupportedSchema(Exception):
    """The database is not a supported enrichment cache."""


def _storage_failure(exc: sqlite3.Error) -> bool:
    # SQLite extended result codes retain the primary code in the low byte.
    code = getattr(exc, "sqlite_errorcode", None)
    return code is not None and (code & 0xff) in {
        sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_CANTOPEN,
        sqlite3.SQLITE_IOERR, sqlite3.SQLITE_FULL, sqlite3.SQLITE_READONLY,
        sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB, sqlite3.SQLITE_PERM,
    }


def _validate_schema(connection: sqlite3.Connection) -> None:
    columns = connection.execute("PRAGMA table_info(enrichment_cache)").fetchall()
    expected = {
        "provider": ("TEXT", 1, 1), "stop_id": ("TEXT", 1, 2),
        "input_fingerprint": ("TEXT", 1, 3), "schema_version": ("INTEGER", 1, 0),
        "status": ("TEXT", 1, 0), "payload_json": ("TEXT", 1, 0),
        "fetched_at": ("TEXT", 1, 0), "expires_at": ("TEXT", 1, 0),
    }
    actual = {name: (kind.upper(), notnull, pk) for _, name, kind, notnull, _, pk in columns}
    if actual != expected:
        raise _UnsupportedSchema()


def _decode_row(row, provider: str, stop_id: str):
    """Validate a stored row independently of its freshness."""
    if row is None:
        return None
    version, status, payload, fetched_at, expires_at = row
    try:
        if version != PAYLOAD_VERSION:
            return None
        fetched, expires = _parse_timestamp(fetched_at), _parse_timestamp(expires_at)
        record = PlaceEnrichment.model_validate_json(payload)
        if (record.stop_id != stop_id or record.status != status
                or record.status == "unavailable"
                or any(fact.source.provider != provider for fact in record.facts)
                or expires != fetched + _ttl(record)):
            return None
        return record, fetched, expires
    except (ValidationError, ValueError, OverflowError):
        return None


_SELECT_ROW = (
    "SELECT schema_version, status, payload_json, fetched_at, expires_at "
    "FROM enrichment_cache WHERE provider = ? AND stop_id = ? AND input_fingerprint = ?"
)


class EnrichmentCache:
    """Explicitly initialized cache. Expected storage failures bypass caching."""

    def __init__(self, database_path: Path | None = None) -> None:
        self.path = (database_path if database_path is not None else enrichment_cache_path()).resolve()
        self._check_path()

    def _check_path(self) -> None:
        configured = os.environ.get("TRAVELFREE_OSM_DATABASE", "").strip()
        if not configured:
            return
        osm_path = Path(configured).resolve()
        cache_path = self.path.resolve()
        if cache_path == osm_path:
            raise ValueError("enrichment cache must be separate from the OSM database")
        if cache_path.exists() and osm_path.exists() and cache_path.samefile(osm_path):
            raise ValueError("enrichment cache must be separate from the OSM database")

    def _connect(self, *, create: bool = False) -> sqlite3.Connection:
        self._check_path()
        uri = self.path.resolve().as_uri() + ("?mode=rwc" if create else "?mode=rw")
        connection = sqlite3.connect(uri, uri=True, timeout=SQLITE_TIMEOUT)
        if not create:
            try:
                if connection.execute("PRAGMA user_version").fetchone()[0] != DATABASE_VERSION:
                    raise _UnsupportedSchema()
            except BaseException:
                connection.close()
                raise
        return connection

    def initialize(self) -> bool:
        """Create a new cache or open a compatible one. Never replace existing data."""
        try:
            self._check_path()
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with closing(self._connect(create=True)) as connection, connection:
                connection.execute("BEGIN IMMEDIATE")
                version = connection.execute("PRAGMA user_version").fetchone()[0]
                if version == DATABASE_VERSION:
                    _validate_schema(connection)
                    return True
                tables = connection.execute(
                    "SELECT name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'"
                ).fetchall()
                if version != 0 or tables:
                    raise _UnsupportedSchema()
                connection.execute(_SCHEMA)
                connection.execute("CREATE INDEX idx_enrichment_cache_expiry ON enrichment_cache (expires_at)")
                connection.execute(f"PRAGMA user_version = {DATABASE_VERSION}")
            return True
        except (OSError, sqlite3.Error, _UnsupportedSchema) as exc:
            if isinstance(exc, sqlite3.Error) and not _storage_failure(exc):
                raise
            logger.warning("Enrichment cache initialization unavailable (%s)", type(exc).__name__)
            return False

    def lookup(
        self, provider: EnrichmentProvider, stop_id: str, input_fingerprint: str, *, now: datetime,
    ) -> CacheLookup:
        key = _key(provider, stop_id, input_fingerprint)
        now = _utc(now)
        try:
            with closing(self._connect()) as connection:
                row = connection.execute(_SELECT_ROW, key).fetchone()
        except (OSError, sqlite3.Error, _UnsupportedSchema) as exc:
            if isinstance(exc, sqlite3.Error) and not _storage_failure(exc):
                raise
            logger.warning("Enrichment cache lookup unavailable (%s)", type(exc).__name__)
            return CacheLookup("miss")
        decoded = _decode_row(row, provider, stop_id)
        if decoded is None:
            return CacheLookup("miss")
        record, fetched, expires = decoded
        if now < fetched:
            return CacheLookup("miss")
        if now >= expires:
            return CacheLookup("expired")
        return CacheLookup("fresh", record)

    def store(
        self, provider: EnrichmentProvider, stop_id: str, input_fingerprint: str,
        record: PlaceEnrichment, *, fetched_at: datetime, definitive: bool,
    ) -> bool:
        """Return True when a row is written, False for an older write or storage failure."""
        key = _key(provider, stop_id, input_fingerprint)
        fetched = _utc(fetched_at)
        if definitive is not True:
            raise ValueError("temporary results cannot be cached")
        # Revalidate even model instances, whose nested fields may have been mutated.
        if not isinstance(record, PlaceEnrichment):
            raise TypeError("record must be a PlaceEnrichment")
        record = PlaceEnrichment.model_validate(record.model_dump(mode="python", warnings="error"))
        if record.stop_id != stop_id:
            raise ValueError("record stop_id does not match cache key")
        if record.status == "unavailable":
            raise ValueError("unavailable results cannot be cached")
        if any(fact.source.provider != provider for fact in record.facts):
            raise ValueError("record source provider does not match cache key")
        ttl = _ttl(record)
        values = (*key, PAYLOAD_VERSION, record.status, record.model_dump_json(),
                  _timestamp(fetched), _timestamp(fetched + ttl))
        try:
            with closing(self._connect()) as connection, connection:
                # Serialize the read and write so concurrent writers cannot race.
                connection.execute("BEGIN IMMEDIATE")
                existing = _decode_row(connection.execute(_SELECT_ROW, key).fetchone(), provider, stop_id)
                if existing is not None and fetched < existing[1]:
                    return False
                connection.execute("""
                    INSERT INTO enrichment_cache
                        (provider, stop_id, input_fingerprint, schema_version, status, payload_json, fetched_at, expires_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (provider, stop_id, input_fingerprint) DO UPDATE SET
                        schema_version = excluded.schema_version, status = excluded.status,
                        payload_json = excluded.payload_json, fetched_at = excluded.fetched_at,
                        expires_at = excluded.expires_at
                """, values)
            return True
        except (OSError, sqlite3.Error, _UnsupportedSchema) as exc:
            if isinstance(exc, sqlite3.Error) and not _storage_failure(exc):
                raise
            logger.warning("Enrichment cache write unavailable (%s)", type(exc).__name__)
            return False
