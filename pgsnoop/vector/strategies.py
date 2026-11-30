from collections.abc import Sequence
from dataclasses import dataclass
from math import hypot, isfinite

from django.db import DEFAULT_DB_ALIAS, transaction
from django.db.models import F, FloatField, OuterRef, Q, Subquery, Value
from pgvector.django import CosineDistance

from pgsnoop.models import SearchDocument
from pgsnoop.strategies import Match
from pgsnoop.types import Tier

from .models import DIMENSIONS, SearchEmbedding


def _unit_vector(embedding: Sequence[float]) -> list[float]:
    values = list(map(float, embedding))
    if len(values) != DIMENSIONS or not any(values) or not all(map(isfinite, values)):
        raise ValueError(f"Expected a nonzero {DIMENSIONS}-dimension cosine embedding.")
    # Scale before taking the norm so finite inputs also fit pgvector's float32 storage.
    scale = max(map(abs, values))
    scaled = [value / scale for value in values]
    length = hypot(*scaled)
    return [value / length for value in scaled]


def store_embedding(
    document_id: int, revision: int, embedding: Sequence[float], *, using: str = DEFAULT_DB_ALIAS
) -> bool:
    """Publish an externally computed embedding only for the document revision it describes."""
    values = _unit_vector(embedding)
    with transaction.atomic(using=using):
        matching_revision = (
            SearchDocument.objects.using(using)
            .select_for_update()
            .filter(
                pk=document_id,
                revision=revision,
            )
        )
        if not matching_revision.exists():
            return False
        SearchEmbedding.objects.using(using).update_or_create(
            document_id=document_id,
            defaults={"document_revision": revision, "embedding": values},
        )
    return True


@dataclass(frozen=True, slots=True)
class SemanticMatch:
    tier: int = Tier.SEMANTIC
    min_similarity: float = 0.2
    shortlist_factor: int = 4

    def __post_init__(self):
        if not -1 <= self.min_similarity <= 1 or not 1 <= self.shortlist_factor <= 10:
            raise ValueError("Invalid semantic similarity or shortlist size.")

    def match(self, query, documents, *, limit):
        if query.embedding is None:
            return None
        distance = CosineDistance("embedding", _unit_vector(query.embedding))
        current = (
            SearchEmbedding.objects.using(documents.db)
            .filter(
                document_revision=F("document__revision"),
            )
            .alias(distance=distance)
        )
        # Keep the distance operator as the first, ascending order expression so PostgreSQL
        # can use HNSW. The engine applies deterministic ordering within the shortlist.
        shortlist = (
            current.filter(
                document_id__in=Subquery(documents.order_by().values("pk")),
                distance__lte=1 - self.min_similarity,
            )
            .order_by("distance")
            .values("document_id")[: limit * self.shortlist_factor]
        )
        score = (
            current.filter(document_id=OuterRef("pk"))
            .annotate(
                score=Value(1.0) - F("distance"),
            )
            .values("score")[:1]
        )
        return Match(Q(pk__in=Subquery(shortlist)), Subquery(score, output_field=FloatField()))
