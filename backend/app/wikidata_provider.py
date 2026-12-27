"""Pure normalization of wbgetentities responses. No network access."""

from dataclasses import dataclass
from datetime import date, datetime
import math
import re

from pydantic import AwareDatetime, TypeAdapter, ValidationError

from app.enrichment import (
    EnrichmentFact, EnrichmentSource, PlaceEnrichment, WikidataId,
    WikidataIdentity, validate_wikidata_identity,
)
from app.places import OSMPlace

_QID = TypeAdapter(WikidataId)
_TIME = re.compile(r"\+([0-9]{4})-([0-9]{2})-([0-9]{2})T00:00:00Z")
# Only direct, well-understood instance classes. No subclass inference.
_CATEGORIES = {
    "Q11707": "restaurant",
    "Q30022": "cafe",
    "Q570116": "tourist_attraction",
    "Q57831": "historical_attraction",
}


class MalformedWikidataIdentity(ValueError):
    """Supplied identity evidence has an invalid structure or value."""


@dataclass(frozen=True)
class ParsedWikidataEntity:
    entity_id: str
    labels: dict[str, str]
    aliases: dict[str, tuple[str, ...]]
    descriptions: dict[str, str]
    instance_ids: tuple[str, ...]
    country_ids: tuple[str, ...]
    coordinates: tuple[tuple[float, float], ...]
    inception: str | None
    heritage_ids: tuple[str, ...]
    revision_id: str | None


def _qid(value) -> str | None:
    try:
        return _QID.validate_python(value, strict=True)
    except ValidationError:
        return None


def _text_entry(value, language: str, limit: int) -> str | None:
    if not isinstance(value, dict) or value.get("language") != language:
        return None
    text = value.get("value")
    if not isinstance(text, str):
        return None
    text = text.strip()
    return text if 0 < len(text) <= limit else None


def _language_text(values, limit: int) -> dict[str, str]:
    if not isinstance(values, dict):
        return {}
    result = {}
    for language in ("en", "hi"):
        text = _text_entry(values.get(language), language, limit)
        if text:
            result[language] = text
    return result


def _aliases(values) -> dict[str, tuple[str, ...]]:
    if not isinstance(values, dict):
        return {}
    result = {}
    for language in ("en", "hi"):
        entries = values.get(language)
        if isinstance(entries, list):
            texts = dict.fromkeys(
                text for entry in entries if (text := _text_entry(entry, language, 200))
            )
            if texts:
                result[language] = tuple(texts)
    return result


def _best_statements(claims, property_id: str) -> list:
    if not isinstance(claims, dict) or not isinstance(claims.get(property_id), list):
        return []
    statements = claims[property_id]
    preferred = any(isinstance(s, dict) and s.get("rank") == "preferred" for s in statements)
    rank = "preferred" if preferred else "normal"
    return [s for s in statements if isinstance(s, dict) and s.get("rank") == rank]


def _unqualified(statement: dict) -> bool:
    qualifiers = statement.get("qualifiers", {})
    return isinstance(qualifiers, dict) and not qualifiers


def _values(claims, property_id: str, datatype: str, value_type: str) -> list:
    # The current fact contract cannot express qualifiers, including end dates.
    values = []
    for statement in _best_statements(claims, property_id):
        if not _unqualified(statement):
            continue
        snak = statement.get("mainsnak")
        if (not isinstance(snak, dict) or snak.get("snaktype") != "value"
                or snak.get("property") != property_id or snak.get("datatype") != datatype):
            continue
        data = snak.get("datavalue")
        if isinstance(data, dict) and data.get("type") == value_type and "value" in data:
            values.append(data["value"])
    return values


def _item_ids(claims, property_id: str) -> tuple[str, ...]:
    ids = []
    for value in _values(claims, property_id, "wikibase-item", "wikibase-entityid"):
        if not isinstance(value, dict) or value.get("entity-type") != "item":
            continue
        item = _qid(value.get("id"))
        numeric = value.get("numeric-id")
        if item and (numeric is None or (type(numeric) is int and str(numeric) == item[1:])):
            ids.append(item)
    return tuple(dict.fromkeys(ids))


def _coordinates(claims) -> tuple[tuple[float, float], ...]:
    points = []
    for value in _values(claims, "P625", "globe-coordinate", "globecoordinate"):
        if not isinstance(value, dict) or value.get("globe") not in (
            "http://www.wikidata.org/entity/Q2", "https://www.wikidata.org/entity/Q2",
        ):
            continue
        lat, lon = value.get("latitude"), value.get("longitude")
        if (type(lat) not in (int, float) or type(lon) not in (int, float)
                or not -90 <= lat <= 90 or not -180 <= lon <= 180
                or not math.isfinite(lat) or not math.isfinite(lon)):
            continue
        points.append((float(lat), float(lon)))
    return tuple(dict.fromkeys(points))


def _inception(claims) -> str | None:
    dates = []
    for value in _values(claims, "P571", "time", "time"):
        if not isinstance(value, dict) or value.get("calendarmodel") not in (
            "http://www.wikidata.org/entity/Q1985727", "https://www.wikidata.org/entity/Q1985727",
        ):
            continue
        precision = value.get("precision")
        if (type(precision) is not int or precision not in (9, 10, 11)
                or any(value.get(k, 0) != 0 for k in ("before", "after", "timezone"))):
            continue
        raw = value.get("time")
        match = _TIME.fullmatch(raw) if isinstance(raw, str) else None
        if not match:
            continue
        year, month, day = map(int, match.groups())
        try:
            # Zero components are placeholders only below the stated precision.
            if year == 0 or not 0 <= month <= 12 or (month == 0 and day != 0):
                continue
            if day:
                date(year, month, day)
            elif precision == 11:
                continue
            if precision >= 10 and month == 0:
                continue
            if precision == 9:
                date(year, 1, 1)
                text = f"{year:04d}"
            elif precision == 10:
                date(year, month, 1)
                text = f"{year:04d}-{month:02d}"
            else:
                text = date(year, month, day).isoformat()
        except ValueError:
            continue
        dates.append(text)
    unique = tuple(dict.fromkeys(dates))
    return unique[0] if len(unique) == 1 else None


def normalize_wikidata_entity(entity: dict) -> ParsedWikidataEntity | None:
    """Normalize supported fields of a single item, skipping unsupported claims."""
    if not isinstance(entity, dict):
        return None
    entity_id = _qid(entity.get("id"))
    if not entity_id or entity.get("type") != "item" or "missing" in entity:
        return None
    claims = entity.get("claims")
    revision = entity.get("lastrevid")
    return ParsedWikidataEntity(
        entity_id=entity_id,
        labels=_language_text(entity.get("labels"), 200),
        aliases=_aliases(entity.get("aliases")),
        descriptions=_language_text(entity.get("descriptions"), 1000),
        instance_ids=_item_ids(claims, "P31"),
        country_ids=_item_ids(claims, "P17"),
        coordinates=_coordinates(claims),
        inception=_inception(claims),
        heritage_ids=_item_ids(claims, "P1435"),
        revision_id=str(revision) if type(revision) is int and 0 < revision <= 2**63 - 1 else None,
    )


def _identity_claim_quality(claims, property_id: str) -> str:
    """Distinguish malformed claims from valid but unsupported qualifiers/globes."""
    if not isinstance(claims, dict):
        return "malformed"
    if property_id not in claims:
        return "valid"
    statements = claims[property_id]
    if not isinstance(statements, list) or any(
        not isinstance(s, dict) or s.get("rank") not in ("normal", "preferred", "deprecated")
        for s in statements
    ):
        return "malformed"
    quality = "valid"
    for statement in _best_statements(claims, property_id):
        qualifiers = statement.get("qualifiers", {})
        if not isinstance(qualifiers, dict):
            return "malformed"
        single = {property_id: [{**statement, "qualifiers": {}}]}
        values = _coordinates(single) if property_id == "P625" else _item_ids(single, property_id)
        if not values and property_id == "P625":
            raw_values = _values(single, property_id, "globe-coordinate", "globecoordinate")
            if len(raw_values) == 1 and isinstance(raw_values[0], dict):
                value = raw_values[0]
                globe = value.get("globe")
                lat, lon = value.get("latitude"), value.get("longitude")
                if (isinstance(globe, str) and globe.startswith(("http://", "https://"))
                        and type(lat) in (int, float) and type(lon) in (int, float)
                        and -90 <= lat <= 90 and -180 <= lon <= 180):
                    quality = "unsupported"
                    continue
        if not values:
            return "malformed"
        if qualifiers:
            quality = "unsupported"
    return quality


def _identity_text_complete(raw: dict) -> bool:
    for field in ("labels", "aliases"):
        if field not in raw:
            continue
        values = raw[field]
        if not isinstance(values, dict):
            return False
        for language in ("en", "hi"):
            if language not in values:
                continue
            entries = values[language] if field == "aliases" else [values[language]]
            if not isinstance(entries, list) or any(
                _text_entry(entry, language, 200) is None for entry in entries
            ):
                return False
    return True


def parse_wikidata_response(
    response: dict, place: OSMPlace, *, retrieved_at: datetime, raise_on_malformed_identity: bool = False,
) -> PlaceEnrichment:
    """Parse one explicitly referenced item. The caller supplies the retrieval time."""
    retrieved_at = TypeAdapter(AwareDatetime).validate_python(retrieved_at)
    reference = _qid(place.tags.get("wikidata"))
    if reference is None:
        return PlaceEnrichment(stop_id=place.stop_id, status="unmatched")
    if not isinstance(response, dict) or not isinstance(response.get("entities"), dict):
        return PlaceEnrichment(stop_id=place.stop_id, status="unavailable")
    raw = response["entities"].get(reference)
    returned_id = _qid(raw.get("id")) if isinstance(raw, dict) else None
    if returned_id is None:
        return PlaceEnrichment(stop_id=place.stop_id, status="unavailable")
    id_match = validate_wikidata_identity(place, {"entity_id": returned_id})
    if id_match.status != "matched":
        return PlaceEnrichment(stop_id=place.stop_id, status=id_match.status, evidence=id_match.evidence)
    if "missing" in raw:
        return PlaceEnrichment(stop_id=place.stop_id, status="unmatched")
    entity = normalize_wikidata_entity(raw)
    if entity is None:
        return PlaceEnrichment(stop_id=place.stop_id, status="unavailable")

    claims = raw.get("claims", {})
    qualities = [_identity_claim_quality(claims, prop) for prop in ("P31", "P625")]
    if not _identity_text_complete(raw) or "malformed" in qualities:
        if raise_on_malformed_identity:
            raise MalformedWikidataIdentity("malformed Wikidata identity evidence")
        return PlaceEnrichment(stop_id=place.stop_id, status="ambiguous")
    if "unsupported" in qualities:
        return PlaceEnrichment(stop_id=place.stop_id, status="ambiguous")
    unknown_classes = any(item not in _CATEGORIES for item in entity.instance_ids)
    categories = {_CATEGORIES[item] for item in entity.instance_ids if item in _CATEGORIES}
    if len(entity.coordinates) > 1 or len(categories) > 1:
        return PlaceEnrichment(stop_id=place.stop_id, status="ambiguous", evidence="conflicting")
    point = entity.coordinates[0] if entity.coordinates else (None, None)
    labels = [*entity.labels.values(), *(text for group in entity.aliases.values() for text in group)]
    identity = WikidataIdentity(
        entity_id=entity.entity_id, labels=labels, latitude=point[0], longitude=point[1],
        category=next(iter(categories)) if categories else None,
    )
    match = validate_wikidata_identity(place, identity)
    if match.status != "matched":
        return PlaceEnrichment(stop_id=place.stop_id, status=match.status, evidence=match.evidence)
    if unknown_classes:
        # Unknown classes cannot corroborate identity or safely be ignored.
        return PlaceEnrichment(stop_id=place.stop_id, status="ambiguous")
    facts = []
    if match.can_provide_facts:
        def add(kind, value, language=None):
            source = EnrichmentSource(
                provider="wikidata", entity_id=entity.entity_id,
                url=f"https://www.wikidata.org/wiki/{entity.entity_id}",
                retrieved_at=retrieved_at, language=language, revision_id=entity.revision_id,
            )
            facts.append(EnrichmentFact(kind=kind, value=value, source=source))

        for language, description in entity.descriptions.items():
            add("description", description, language)
        for item in entity.instance_ids:
            add("instance_of", item)
        if entity.inception:
            add("inception", entity.inception)
        for item in entity.heritage_ids:
            add("heritage_designation", item)
    return PlaceEnrichment(
        stop_id=place.stop_id, status="matched", entity_id=match.entity_id,
        matched_by="osm_wikidata_tag", evidence=match.evidence, facts=facts,
    )
