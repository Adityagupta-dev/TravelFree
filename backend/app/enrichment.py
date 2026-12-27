"""Validated contracts for optional place enrichment."""

from dataclasses import dataclass
import math
from typing import Annotated, Literal
import unicodedata

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    StringConstraints,
    TypeAdapter,
    ValidationError,
    model_validator,
)

from app.places import OSMPlace
from app.schemas import PlaceCategory


EnrichmentProvider = Literal["wikidata"]
EnrichmentStatus = Literal["matched", "unmatched", "ambiguous", "unavailable"]
MatchMethod = Literal["osm_wikidata_tag"]
EvidenceClassification = Literal["corroborated", "reference_only", "conflicting"]
WikidataId = Annotated[str, StringConstraints(pattern=r"^Q[1-9][0-9]{0,19}$")]
ShortText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
FactText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]


class EnrichmentSource(BaseModel):
    """Provenance for one fact, including its source and retrieval time."""

    model_config = ConfigDict(extra="forbid")

    provider: EnrichmentProvider
    entity_id: WikidataId
    url: HttpUrl
    retrieved_at: AwareDatetime
    language: ShortText | None = None
    license_name: ShortText | None = None
    license_url: HttpUrl | None = None
    attribution: FactText | None = None
    revision_id: ShortText | None = None


class EnrichmentFact(BaseModel):
    """A bounded source-supported value with mandatory provenance."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal[
        "description", "history", "cultural_significance", "instance_of",
        "inception", "heritage_designation",
    ]
    value: FactText
    source: EnrichmentSource


class PlaceEnrichment(BaseModel):
    """Enrichment for one selected stop, including unsuccessful outcomes."""

    model_config = ConfigDict(extra="forbid")

    stop_id: ShortText
    status: EnrichmentStatus
    entity_id: WikidataId | None = None
    matched_by: MatchMethod | None = None
    evidence: EvidenceClassification | None = None
    facts: list[EnrichmentFact] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_status(self) -> "PlaceEnrichment":
        if self.status == "matched":
            if self.entity_id is None or self.matched_by is None:
                raise ValueError("matched results require an entity ID and matching method")
            if self.evidence not in {"corroborated", "reference_only"}:
                raise ValueError("matched results require non-conflicting evidence classification")
            if self.facts and self.evidence != "corroborated":
                raise ValueError("facts require corroborated identity evidence")
            if any(fact.source.entity_id != self.entity_id for fact in self.facts):
                raise ValueError("fact source entity IDs must match the selected entity")
        elif self.entity_id is not None or self.matched_by is not None or self.facts:
            raise ValueError("only matched results may contain an entity ID, method or facts")
        elif self.evidence not in {None, "conflicting"}:
            raise ValueError("non-matched results cannot carry positive identity evidence")
        return self


class WikidataIdentity(BaseModel):
    """Normalized identity evidence supplied by a future provider."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    entity_id: WikidataId
    labels: list[ShortText] = Field(default_factory=list)
    latitude: Annotated[float, Field(ge=-90, le=90, allow_inf_nan=False)] | None = None
    longitude: Annotated[float, Field(ge=-180, le=180, allow_inf_nan=False)] | None = None
    category: PlaceCategory | None = None

    @model_validator(mode="after")
    def coordinate_pair(self) -> "WikidataIdentity":
        if (self.latitude is None) != (self.longitude is None):
            raise ValueError("coordinates must be supplied together")
        return self


IdentityStatus = Literal["matched", "unmatched", "ambiguous"]
IdentityReason = Literal[
    "explicit_reference", "missing_reference", "invalid_reference", "id_mismatch",
    "malformed_entity", "invalid_place", "name_conflict", "coordinate_conflict",
    "category_conflict",
]


@dataclass(frozen=True)
class IdentityValidationResult:
    status: IdentityStatus
    reason: IdentityReason
    entity_id: str | None = None
    evidence: EvidenceClassification | None = None

    @property
    def can_provide_facts(self) -> bool:
        return self.status == "matched" and self.evidence == "corroborated"


_WIKIDATA_ID = TypeAdapter(WikidataId)
# Point-to-point limits in metres. Overpass way/relation centres are bounding-box
# centres, which can be far from a Wikidata representative point or outside the
# feature itself. A distance conflict needs review for large features.
_MAX_IDENTITY_DISTANCE_M = {
    "fuel": 100, "restaurant": 100, "cafe": 100, "viewpoint": 250,
    "historical_attraction": 500, "natural_attraction": 1000, "tourist_attraction": 500,
}

# A generic tourist attraction can describe a historical or natural attraction.
# Other cross-category pairs require review.
_COMPATIBLE_CATEGORIES = {
    frozenset(("historical_attraction", "tourist_attraction")),
    frozenset(("natural_attraction", "tourist_attraction")),
}


def _compatible_categories(first: str, second: str) -> bool:
    return first == second or frozenset((first, second)) in _COMPATIBLE_CATEGORIES


def _identity_name(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def _identity_distance_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    lat1, lon1, lat2, lon2 = map(math.radians, (lat1, lon1, lat2, lon2))
    a = math.sin((lat2 - lat1) / 2) ** 2 + (
        math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    )
    return 6_371_000 * 2 * math.asin(math.sqrt(min(1.0, max(0.0, a))))


def validate_wikidata_identity(
    place: OSMPlace, entity: WikidataIdentity | dict,
) -> IdentityValidationResult:
    """Validate an explicit OSM reference using available corroborating evidence."""
    reference = place.tags.get("wikidata")
    if reference is None or reference == "":
        return IdentityValidationResult("unmatched", "missing_reference")
    try:
        reference = _WIKIDATA_ID.validate_python(reference, strict=True)
    except ValidationError:
        return IdentityValidationResult("unmatched", "invalid_reference")
    try:
        record = WikidataIdentity.model_validate(entity)
    except ValidationError:
        return IdentityValidationResult("ambiguous", "malformed_entity")
    if record.entity_id != reference:
        return IdentityValidationResult("unmatched", "id_mismatch", evidence="conflicting")

    if place.category not in _MAX_IDENTITY_DISTANCE_M or any(
        isinstance(v, bool) or not isinstance(v, (int, float))
        or not -limit <= v <= limit
        for v, limit in ((place.latitude, 90), (place.longitude, 180))
    ) or (place.name is not None and not isinstance(place.name, str)):
        return IdentityValidationResult("ambiguous", "invalid_place")

    name = _identity_name(place.name or "")
    name_comparable = bool(name and record.labels)
    if name_comparable and name not in {_identity_name(label) for label in record.labels}:
        return IdentityValidationResult("ambiguous", "name_conflict", evidence="conflicting")
    category_comparable = record.category is not None
    if category_comparable and not _compatible_categories(place.category, record.category):
        return IdentityValidationResult("ambiguous", "category_conflict", evidence="conflicting")
    coordinates_comparable = record.latitude is not None
    if coordinates_comparable:
        distance = _identity_distance_m(
            place.latitude, place.longitude, record.latitude, record.longitude,
        )
        limit = _MAX_IDENTITY_DISTANCE_M[place.category]
        # Treat floating-point noise at the boundary as equal to the limit.
        if distance > limit and not math.isclose(distance, limit, rel_tol=0, abs_tol=1e-6):
            return IdentityValidationResult("ambiguous", "coordinate_conflict", evidence="conflicting")
    # An exact name, or proximity together with a compatible category, provides
    # independent corroboration. Either proximity or category alone is weak.
    evidence = "corroborated" if name_comparable or (coordinates_comparable and category_comparable) else "reference_only"
    return IdentityValidationResult("matched", "explicit_reference", reference, evidence)
