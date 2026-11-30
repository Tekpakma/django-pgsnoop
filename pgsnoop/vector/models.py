from django.db import models
from pgvector.django import HnswIndex, VectorField

from pgsnoop.models import SearchDocument

DIMENSIONS = 384


class SearchEmbedding(models.Model):
    document = models.OneToOneField(
        SearchDocument,
        on_delete=models.CASCADE,
        db_constraint=False,
        primary_key=True,
    )
    document_revision = models.PositiveBigIntegerField()
    embedding = VectorField(dimensions=DIMENSIONS)

    class Meta:
        indexes = [
            HnswIndex(
                fields=["embedding"],
                opclasses=["vector_cosine_ops"],
                name="pgsnoop_embedding_hnsw",
                m=16,
                ef_construction=64,
            )
        ]
