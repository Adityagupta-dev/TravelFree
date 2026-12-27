"""Cache-first enrichment of selected OSM places.

The caller owns the injected HTTP client and must close it. The service never
closes it. Load the application environment before calling this service.
"""

import asyncio
from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime, timezone
import logging
import sqlite3

import httpx
from pydantic import TypeAdapter, ValidationError

from app.enrichment import PlaceEnrichment, WikidataId
from app.config import wikidata_user_agent
from app.enrichment_cache import EnrichmentCache, _storage_failure, fingerprint_place
from app.places import OSMPlace
from app.latency import count, timed
from app.wikidata_http import WikidataHttpAdapter, WikidataProviderError

logger = logging.getLogger(__name__)
_QID = TypeAdapter(WikidataId)


def _has_wikidata_reference(place: OSMPlace) -> bool:
    try:
        _QID.validate_python(place.tags.get("wikidata"), strict=True)
    except ValidationError:
        return False
    return True


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def enrich_selected_places(
    places: Sequence[OSMPlace],
    client: httpx.AsyncClient,
    *,
    cache: EnrichmentCache | None = None,
) -> dict[str, PlaceEnrichment]:
    """Enrich explicitly referenced selected places using a caller-owned client.

    Places without valid references are omitted. Provider failures are returned
    as unavailable; cancellation and unexpected errors propagate. The default
    cache is initialized only when there are eligible places.
    """
    # OSMPlace is frozen, but its tags dictionary is mutable. Copy it before
    # yielding so the fingerprint and provider request use the same reference.
    selected = [replace(place, tags=dict(place.tags)) for place in places]
    if len({place.stop_id for place in selected}) != len(selected):
        raise ValueError("selected places must have unique stop IDs")
    eligible = [place for place in selected if _has_wikidata_reference(place)]
    if not eligible:
        return {}

    try:
        with timed("trip.ai.batch.cache_init") as timing:
            if cache is None:
                cache = EnrichmentCache()
            timing["available"] = await asyncio.to_thread(cache.initialize)
            if not timing["available"]:
                cache = None
    except (OSError, sqlite3.Error) as exc:
        if isinstance(exc, sqlite3.Error) and not _storage_failure(exc):
            raise
        logger.warning("Place enrichment cache initialization failed (%s)", type(exc).__name__)
        cache = None

    adapter = None
    configuration_unavailable = False
    results: dict[str, PlaceEnrichment] = {}
    for place in eligible:
        fingerprint = fingerprint_place(place)
        if cache is not None:
            try:
                with timed("trip.ai.batch.cache_read") as timing:
                    lookup = await asyncio.to_thread(
                        cache.lookup, "wikidata", place.stop_id, fingerprint, now=_now(),
                    )
                    timing["state"] = lookup.state
            except (OSError, sqlite3.Error) as exc:
                if isinstance(exc, sqlite3.Error) and not _storage_failure(exc):
                    raise
                logger.warning("Place enrichment cache lookup failed (%s)", type(exc).__name__)
                lookup = None
            if lookup is not None and lookup.state == "fresh" and lookup.record is not None:
                record = lookup.record
                if (record.stop_id == place.stop_id and
                        (record.status != "matched" or record.entity_id == place.tags["wikidata"])):
                    results[place.stop_id] = record
                    count("cache_hits")
                    continue
            count("cache_misses")
        else:
            count("cache_bypasses")

        if adapter is None:
            if not configuration_unavailable:
                try:
                    agent = wikidata_user_agent()
                except ValueError:
                    logger.warning("Wikidata User-Agent configuration unavailable")
                    configuration_unavailable = True
                else:
                    adapter = WikidataHttpAdapter(client, user_agent=agent)
            if configuration_unavailable:
                results[place.stop_id] = PlaceEnrichment(stop_id=place.stop_id, status="unavailable")
                continue
        try:
            with timed("trip.ai.batch.fetch") as timing:
                try:
                    record = await adapter.fetch(place)
                except WikidataProviderError as exc:
                    timing.update(kind=exc.kind, last_kind=exc.last_kind)
                    raise
                timing["status"] = record.status
        except WikidataProviderError as exc:
            logger.warning("Wikidata enrichment unavailable (%s)", exc.kind)
            results[place.stop_id] = PlaceEnrichment(stop_id=place.stop_id, status="unavailable")
            continue

        results[place.stop_id] = record
        if cache is not None and record.status != "unavailable":
            try:
                with timed("trip.ai.batch.cache_write") as timing:
                    timing["written"] = await asyncio.to_thread(
                        cache.store, "wikidata", place.stop_id, fingerprint, record,
                        fetched_at=_now(), definitive=True,
                    )
            except (OSError, sqlite3.Error) as exc:
                if isinstance(exc, sqlite3.Error) and not _storage_failure(exc):
                    raise
                logger.warning("Place enrichment cache write failed (%s)", type(exc).__name__)

    return results
