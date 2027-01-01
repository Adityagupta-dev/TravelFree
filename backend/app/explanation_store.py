"""Private trip snapshots, validated explanations and local generation accounting."""

from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import secrets
import sqlite3
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, model_validator

from app.config import ai_daily_budget, enrichment_cache_path, explanation_cache_path
from app.enrichment import PlaceEnrichment, WikidataId
from app.enrichment_cache import (
    MATCHING_POLICY_VERSION, POSITIVE_TTL, SQLITE_TIMEOUT,
    _parse_timestamp, _storage_failure, _timestamp, _utc,
)
from app.itinerary_graph import (
    EXPLANATION_PROMPT_VERSION, ExplanationDraft, ExplanationValidationError,
    TripExplanationContext, validate_explanation,
)
from app.llm_provider import openrouter_model
from app.places import OSMPlace
from app.schemas import (
    PlanningOutcomes, ExplanationContextId, FuelStopResult, ItineraryResult, NonNegativeNumber,
    PlaceResult, TripExplanationResult, TripPlanRequest, TripPlanResponse,
)

logger = logging.getLogger(__name__)
DATABASE_VERSION = 2
CONTEXT_VERSION = 1
CONTEXT_TTL = timedelta(minutes=60)
EXPLANATION_VERSION = 1
EXPLANATION_TTL = timedelta(hours=24)
LEASE_TTL = timedelta(seconds=60)
_REFERENCE = TypeAdapter(ExplanationContextId)
_QID = TypeAdapter(WikidataId)


class StoredOSMPlace(PlaceResult):
    """Original identity inputs only. Do not retain the complete OSM tag set."""

    model_config = ConfigDict(extra="forbid", strict=True)
    osm_type: Literal["node", "way", "relation"]
    osm_id: int = Field(gt=0)
    wikidata_id: WikidataId | None = None

    def to_osm_place(self) -> OSMPlace:
        tags = {"wikidata": self.wikidata_id} if self.wikidata_id else {}
        return OSMPlace(**self.model_dump(exclude={"wikidata_id"}), tags=tags)


class StoredTripExplanationContext(PlanningOutcomes):
    """Internal trusted data, never a request body."""

    model_config = ConfigDict(extra="forbid", strict=True)
    schema_version: int = Field(ge=CONTEXT_VERSION, le=CONTEXT_VERSION)
    origin: str
    destination: str
    route_distance_km: NonNegativeNumber
    route_duration_minutes: NonNegativeNumber
    itinerary: ItineraryResult
    fuel_stops: list[FuelStopResult]
    planning_warnings: list[str]
    selected_places: list[StoredOSMPlace]

    @model_validator(mode="after")
    def check_plan(self):
        for location in (self.origin, self.destination):
            if not location or location != location.strip():
                raise ValueError("Expected a validated trip location")
        stops = self.itinerary.stops
        if len(stops) != len(self.selected_places):
            raise ValueError("Every itinerary stop must have one original place")
        seen = set()
        previous_progress = 0.0
        for index, (stop, place) in enumerate(zip(stops, self.selected_places), start=1):
            if stop.sequence != index or stop.stop_id in seen:
                raise ValueError("Invalid stop sequence or duplicate stop ID")
            if stop.route_progress_km < previous_progress:
                raise ValueError("Itinerary is out of route order")
            previous_progress = stop.route_progress_km
            if (place.stop_id != f"{place.osm_type}/{place.osm_id}"
                    or place.stop_id != stop.stop_id or place.name != stop.name
                    or place.category != stop.category or place.latitude != stop.latitude
                    or place.longitude != stop.longitude):
                raise ValueError("Original OSM identity must match the itinerary stop")
            seen.add(stop.stop_id)
        for recommendation in self.fuel_stops:
            station = recommendation.station
            if (station.category != "fuel" or not station.stop_id.strip()
                    or station.stop_id in seen):
                raise ValueError("Fuel stations must have distinct fuel stop IDs")
            seen.add(station.stop_id)
        return self

    @classmethod
    def from_plan(
        cls, request: TripPlanRequest, response: TripPlanResponse, places: tuple[OSMPlace, ...],
    ) -> "StoredTripExplanationContext":
        """Use the original planning result's places, including stops omitted from response.places."""
        by_id = {}
        for place in places:
            by_id.setdefault(place.stop_id, place)
        selected = []
        for stop in response.itinerary.stops:
            place = by_id.get(stop.stop_id)
            if place is None:
                raise ValueError("Missing original itinerary place")
            try:
                qid = _QID.validate_python(place.tags.get("wikidata"), strict=True)
            except ValidationError:
                # As in place_enrichment_service, malformed references are ineligible.
                qid = None
            selected.append(StoredOSMPlace(
                stop_id=place.stop_id, osm_type=place.osm_type, osm_id=place.osm_id,
                name=place.name, category=place.category, latitude=place.latitude,
                longitude=place.longitude, wikidata_id=qid,
            ))
        # Dump nested objects to detach mutable lists and revalidate their contents.
        return cls.model_validate({
            **response.model_dump(include=set(PlanningOutcomes.model_fields)),
            "schema_version": CONTEXT_VERSION,
            "origin": request.origin, "destination": request.destination,
            "route_distance_km": response.route.distance_km,
            "route_duration_minutes": response.route.duration_minutes,
            "itinerary": response.itinerary.model_dump(),
            "fuel_stops": [stop.model_dump() for stop in response.fuel_analysis.recommended_stops],
            "planning_warnings": [*response.warnings, *response.fuel_analysis.warnings],
            "selected_places": selected,
        }, strict=True, extra="forbid")


@dataclass(frozen=True)
class ExplanationInputs:
    """Freeze the exact validated graph input alongside its cache identity."""

    fingerprint: str
    _context_json: str = field(repr=False)
    cacheable: bool

    @classmethod
    def from_snapshot(
        cls, snapshot: StoredTripExplanationContext,
        enrichments: dict[str, PlaceEnrichment] | None = None,
    ) -> "ExplanationInputs":
        snapshot = StoredTripExplanationContext.model_validate(
            snapshot.model_dump(warnings="error"), strict=True, extra="forbid",
        )
        records = enrichments or {}
        graph = TripExplanationContext(
            **snapshot.model_dump(exclude={"schema_version", "selected_places"}),
            place_enrichments=records,
        )
        qids = {p.stop_id: p.wikidata_id for p in snapshot.selected_places}
        for key, record in graph.place_enrichments.items():
            if record.entity_id != qids[key]:
                raise ValueError("Enrichment does not match the original Wikidata reference")
        for record in graph.place_enrichments.values():
            for fact in record.facts:
                fact.source.retrieved_at = _utc(fact.source.retrieved_at)
        payload = {
            "snapshot": snapshot.model_dump(mode="json"),
            "enrichments": graph.model_dump(mode="json")["place_enrichments"],
            "provider": "openrouter",
            "model": openrouter_model(),
            "prompt_version": EXPLANATION_PROMPT_VERSION,
            "result_version": EXPLANATION_VERSION,
            "matching_policy": MATCHING_POLICY_VERSION,
        }
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
        fingerprint = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        cacheable = not any(record.status == "unavailable" for record in records.values())
        return cls(fingerprint, graph.model_dump_json(), cacheable)

    def graph_context(self) -> TripExplanationContext:
        return TripExplanationContext.model_validate_json(self._context_json)

    def validate_result(self, result: TripExplanationResult) -> TripExplanationResult:
        # Graph validation also checks prose, duplicate/unknown IDs and derives references.
        draft = ExplanationDraft.model_validate(
            result.model_dump(exclude={"referenced_stop_ids"}, warnings="error"), strict=True,
        )
        if not draft.summary.strip() or any(not item.explanation.strip() for item in draft.stop_explanations):
            raise ExplanationValidationError("Blank explanation text")
        checked = validate_explanation({"prepared_context": self.graph_context(), "draft": draft})["result"]
        if checked.referenced_stop_ids != result.referenced_stop_ids:
            raise ExplanationValidationError("Inconsistent explanation references")
        return checked

    def expiry(self, created: datetime) -> datetime:
        expires = created + EXPLANATION_TTL
        for record in self.graph_context().place_enrichments.values():
            for fact in record.facts:
                expires = min(expires, fact.source.retrieved_at + POSITIVE_TTL)
        return expires


@dataclass(frozen=True)
class GenerationLease:
    fingerprint: str
    owner: str = field(repr=False)
    expires_at: datetime


@dataclass(frozen=True)
class GenerationDecision:
    status: Literal["cached", "reserved", "in_progress", "exhausted"]
    lease: GenerationLease | None = None
    result: TripExplanationResult | None = None


_SCHEMA = """
CREATE TABLE trip_contexts (
    context_id_hash TEXT NOT NULL PRIMARY KEY,
    schema_version INTEGER NOT NULL,
    context_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
)
"""

_GENERATION_TABLES = {
    "explanation_cache": """CREATE TABLE explanation_cache (
        fingerprint TEXT NOT NULL PRIMARY KEY,
        schema_version INTEGER NOT NULL,
        result_json TEXT NOT NULL,
        created_at TEXT NOT NULL,
        expires_at TEXT NOT NULL
    )""",
    "daily_generation_budget": """CREATE TABLE daily_generation_budget (
        budget_day TEXT NOT NULL PRIMARY KEY,
        attempts INTEGER NOT NULL CHECK (typeof(attempts) = 'integer' AND attempts >= 0)
    )""",
    "generation_leases": """CREATE TABLE generation_leases (
        fingerprint TEXT NOT NULL PRIMARY KEY,
        owner TEXT NOT NULL,
        expires_at TEXT NOT NULL
    )""",
}


def _now() -> datetime:
    return datetime.now(timezone.utc)


class ExplanationStoreUnavailable(Exception):
    """Storage failed or is incompatible. Distinct from an unknown reference."""


def _reference_hash(reference: str) -> str:
    return hashlib.sha256(_REFERENCE.validate_python(reference).encode("ascii")).hexdigest()


class ExplanationStore:
    """Initialize explicitly. Each operation uses its own connection and UTC clock input."""

    def __init__(self, database_path: Path | None = None):
        self.path = (database_path or explanation_cache_path()).resolve()
        self._check_path()

    def _check_path(self):
        protected = [enrichment_cache_path()]
        osm = os.environ.get("TRAVELFREE_OSM_DATABASE", "").strip()
        if osm:
            protected.append(Path(osm).resolve())
        for path in protected:
            if self.path.resolve() == path or (self.path.exists() and path.exists() and self.path.samefile(path)):
                raise ValueError("Trip contexts must be separate from OSM and enrichment databases")

    @contextmanager
    def _connection(self, *, initialize: bool = False, immediate: bool = False):
        try:
            self._check_path()
            if initialize:
                self.path.parent.mkdir(parents=True, exist_ok=True)
            uri = self.path.as_uri() + ("?mode=rwc" if initialize else "?mode=rw")
            with closing(sqlite3.connect(uri, uri=True, timeout=SQLITE_TIMEOUT)) as db, db:
                if initialize or immediate:
                    db.execute("BEGIN IMMEDIATE")
                version = db.execute("PRAGMA user_version").fetchone()[0]
                if initialize and version == 0 and not db.execute(
                    "SELECT 1 FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'"
                ).fetchone():
                    db.execute(_SCHEMA)
                    db.execute("CREATE INDEX idx_trip_contexts_expiry ON trip_contexts(expires_at)")
                    version = 1
                elif version != DATABASE_VERSION and not (initialize and version == 1):
                    raise ExplanationStoreUnavailable("Unsupported database version")
                columns = db.execute("PRAGMA table_info(trip_contexts)").fetchall()
                actual = {name: (kind.upper(), required, pk) for _, name, kind, required, _, pk in columns}
                if actual != {
                    "context_id_hash": ("TEXT", 1, 1), "schema_version": ("INTEGER", 1, 0),
                    "context_json": ("TEXT", 1, 0), "created_at": ("TEXT", 1, 0),
                    "expires_at": ("TEXT", 1, 0),
                }:
                    raise ExplanationStoreUnavailable("Invalid context table")
                if version == 1:
                    # Upgrade only a valid 4A database. Never recreate missing v2 counters.
                    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                                  "AND name NOT IN ('trip_contexts', 'sqlite_sequence')").fetchone():
                        raise ExplanationStoreUnavailable("Unexpected tables in snapshot database")
                    for statement in _GENERATION_TABLES.values():
                        db.execute(statement)
                    db.execute("CREATE INDEX idx_explanation_expiry ON explanation_cache(expires_at)")
                    db.execute(f"PRAGMA user_version = {DATABASE_VERSION}")
                tables = dict(db.execute("SELECT name, sql FROM sqlite_master WHERE type='table'"))
                for name, sql in _GENERATION_TABLES.items():
                    if tables.get(name, "").split() != sql.split():
                        raise ExplanationStoreUnavailable("Invalid explanation storage schema")
                yield db
        except (OSError, sqlite3.Error) as exc:
            if isinstance(exc, sqlite3.Error) and not _storage_failure(exc):
                raise
            raise ExplanationStoreUnavailable("Context storage unavailable") from exc

    def initialize(self) -> bool:
        try:
            with self._connection(initialize=True):
                return True
        except ExplanationStoreUnavailable:
            logger.warning("Trip context storage unavailable")
            return False

    def store(self, context: StoredTripExplanationContext, *, now: datetime) -> str:
        """Return the bearer reference only after the transaction commits."""
        now = _utc(now)
        validated = StoredTripExplanationContext.model_validate(
            context.model_dump(warnings="error"), strict=True, extra="forbid",
        )
        reference = secrets.token_urlsafe(32)
        with self._connection() as db:
            db.execute("DELETE FROM trip_contexts WHERE expires_at <= ?", (_timestamp(now),))
            db.execute(
                "INSERT INTO trip_contexts (context_id_hash, schema_version, context_json, "
                "created_at, expires_at) VALUES (?, ?, ?, ?, ?)",
                (_reference_hash(reference), validated.schema_version, validated.model_dump_json(),
                 _timestamp(now), _timestamp(now + CONTEXT_TTL)),
            )
        return reference

    def lookup(self, reference: str, *, now: datetime) -> StoredTripExplanationContext | None:
        """Unknown, expired or invalid snapshots cannot authorize an explanation."""
        digest = _reference_hash(reference)
        now = _utc(now)
        with self._connection() as db:
            # Even corrupt UTF-8 in a TEXT column should only invalidate this row.
            db.text_factory = lambda raw: raw.decode("utf-8", errors="surrogateescape")
            row = db.execute(
                "SELECT schema_version, context_json, created_at, expires_at "
                "FROM trip_contexts WHERE context_id_hash = ?", (digest,),
            ).fetchone()
        if row is None:
            return None
        version, payload, created_at, expires_at = row
        try:
            created, expires = _parse_timestamp(created_at), _parse_timestamp(expires_at)
            if (version != CONTEXT_VERSION or not isinstance(payload, str)
                    or expires != created + CONTEXT_TTL or not created <= now < expires):
                return None
            return StoredTripExplanationContext.model_validate_json(payload, strict=True, extra="forbid")
        except (ValueError, OverflowError):
            return None

    def cleanup_expired(self, *, now: datetime) -> int:
        cutoff = _timestamp(now)
        with self._connection() as db:
            return db.execute("DELETE FROM trip_contexts WHERE expires_at <= ?", (cutoff,)).rowcount

    @staticmethod
    def _cached(db: sqlite3.Connection, inputs: ExplanationInputs, now: datetime) -> TripExplanationResult | None:
        # Invalid UTF-8 or invalid model output invalidates only the affected row.
        db.text_factory = lambda raw: raw.decode("utf-8", errors="surrogateescape")
        row = db.execute(
            "SELECT schema_version, result_json, created_at, expires_at "
            "FROM explanation_cache WHERE fingerprint = ?", (inputs.fingerprint,),
        ).fetchone()
        if row is None:
            return None
        version, payload, start, end = row
        try:
            created, expires = _parse_timestamp(start), _parse_timestamp(end)
            if (version != EXPLANATION_VERSION or not isinstance(payload, str)
                    or not created <= now < expires or expires != inputs.expiry(created)):
                return None
            result = TripExplanationResult.model_validate_json(payload, strict=True, extra="forbid")
            return inputs.validate_result(result)
        except (ValueError, OverflowError):
            return None

    def lookup_explanation(self, inputs: ExplanationInputs) -> TripExplanationResult | None:
        with self._connection() as db:
            return self._cached(db, inputs, _utc(_now()))

    def reserve_generation(self, inputs: ExplanationInputs) -> GenerationDecision:
        """Call immediately before invocation. Only 'reserved' authorizes one attempt.

        The cache recheck, lease acquisition and quota debit commit together. No
        provider work runs under the write lock. A failed attempt is never refunded.
        """
        with self._connection(immediate=True) as db:
            now = _utc(_now())  # Read after obtaining the lock, including at UTC midnight.
            result = self._cached(db, inputs, now)
            if result is not None:
                return GenerationDecision("cached", result=result)
            db.execute("DELETE FROM generation_leases WHERE expires_at <= ?", (_timestamp(now),))
            if db.execute("SELECT 1 FROM generation_leases WHERE fingerprint = ?",
                          (inputs.fingerprint,)).fetchone():
                return GenerationDecision("in_progress")
            try:
                limit = ai_daily_budget()
            except ValueError as exc:
                raise ExplanationStoreUnavailable("Invalid generation budget") from exc
            day = now.date().isoformat()
            row = db.execute("SELECT attempts FROM daily_generation_budget WHERE budget_day = ?",
                             (day,)).fetchone()
            attempts = row[0] if row else 0
            if type(attempts) is not int or attempts < 0:
                raise ExplanationStoreUnavailable("Invalid generation counter")
            if attempts >= limit:
                return GenerationDecision("exhausted")
            db.execute(
                "INSERT INTO daily_generation_budget (budget_day, attempts) VALUES (?, 1) "
                "ON CONFLICT(budget_day) DO UPDATE SET attempts = attempts + 1", (day,),
            )
            lease = GenerationLease(inputs.fingerprint, secrets.token_urlsafe(32), now + LEASE_TTL)
            db.execute("INSERT INTO generation_leases (fingerprint, owner, expires_at) VALUES (?, ?, ?)",
                       (lease.fingerprint, lease.owner, _timestamp(lease.expires_at)))
            return GenerationDecision("reserved", lease=lease)

    def release_lease(self, lease: GenerationLease) -> bool:
        """Release in finally on failure/cancellation. A successor's lease is untouched."""
        with self._connection() as db:
            return db.execute(
                "DELETE FROM generation_leases WHERE fingerprint = ? AND owner = ?",
                (lease.fingerprint, lease.owner),
            ).rowcount == 1

    def store_explanation(
        self, inputs: ExplanationInputs, lease: GenerationLease, result: TripExplanationResult,
    ) -> bool:
        """Keep the cache-write boolean for callers that only need persistence status."""
        return self.publish_explanation(inputs, lease, result) == "stored"

    def publish_explanation(
        self, inputs: ExplanationInputs, lease: GenerationLease, result: TripExplanationResult,
    ) -> Literal["stored", "uncached", "lease_lost"]:
        """Check ownership and release atomically, even for a non-cacheable success."""
        if inputs.fingerprint != lease.fingerprint:
            raise ValueError("Lease does not match explanation inputs")
        validated = inputs.validate_result(result)
        with self._connection(immediate=True) as db:
            now = _utc(_now())
            timestamp = _timestamp(now)
            owned = db.execute(
                "DELETE FROM generation_leases WHERE fingerprint = ? AND owner = ? AND expires_at > ?",
                (lease.fingerprint, lease.owner, timestamp),
            ).rowcount
            if not owned:
                return "lease_lost"
            if not inputs.cacheable:
                return "uncached"
            expires = inputs.expiry(now)
            if expires <= now:
                return "uncached"
            db.execute("DELETE FROM explanation_cache WHERE expires_at <= ?", (timestamp,))
            db.execute(
                "INSERT INTO explanation_cache (fingerprint, schema_version, result_json, created_at, expires_at) "
                "VALUES (?, ?, ?, ?, ?) ON CONFLICT(fingerprint) DO UPDATE SET "
                "schema_version=excluded.schema_version, result_json=excluded.result_json, "
                "created_at=excluded.created_at, expires_at=excluded.expires_at",
                (inputs.fingerprint, EXPLANATION_VERSION, validated.model_dump_json(), timestamp, _timestamp(expires)),
            )
            return "stored"
