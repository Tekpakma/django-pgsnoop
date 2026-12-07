from typing import cast

from django.contrib.postgres.indexes import GinIndex
from django.contrib.postgres.lookups import TrigramStrictWordSimilar, TrigramWordSimilar
from django.contrib.postgres.search import SearchVectorField
from django.db import models
from django.db.models.functions import Left, Lower, Now


class SearchDocument(models.Model):
    content_type = models.CharField(max_length=255, db_collation="C")
    object_id = models.CharField(max_length=255, db_collation="C")
    title = models.TextField()
    title_key = models.GeneratedField(
        expression=Left(Lower("title"), 512),
        output_field=models.TextField(db_collation="C"),
        db_persist=True,
    )
    description = models.TextField(default="")
    searchable_text = models.TextField()
    vector = SearchVectorField()
    metadata = models.JSONField(default=dict)
    schema_version = models.PositiveIntegerField()
    revision = models.PositiveBigIntegerField(default=1)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["content_type", "object_id"], name="pgsnoop_object_uq"),
        ]
        indexes = [
            models.Index(
                fields=["title_key"], opclasses=["text_pattern_ops"], name="pgsnoop_title_pat"
            ),
            GinIndex(fields=["vector"], name="pgsnoop_vector_gin"),
            GinIndex(
                fields=["searchable_text"], opclasses=["gin_trgm_ops"], name="pgsnoop_text_trgm"
            ),
        ]


class SearchKeyword(models.Model):
    document = models.ForeignKey(
        SearchDocument, on_delete=models.CASCADE, db_index=False, db_constraint=False
    )
    value = models.TextField(db_collation="C")
    boost = models.PositiveSmallIntegerField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["document", "value"], name="pgsnoop_keyword_uq"),
        ]
        indexes = [
            models.Index(
                fields=["value"], opclasses=["text_pattern_ops"], name="pgsnoop_keyword_pat"
            ),
        ]


class OutboxEvent(models.Model):
    content_type = models.CharField(max_length=255, db_collation="C")
    object_id = models.CharField(max_length=255, db_collation="C")
    revision = models.PositiveBigIntegerField(default=1)
    attempts = models.PositiveIntegerField(default=0)
    queued_at = models.DateTimeField(db_default=Now())
    available_at = models.DateTimeField()
    last_error = models.CharField(max_length=128, default="")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["content_type", "object_id"], name="pgsnoop_event_uq"),
        ]
        indexes = [models.Index(fields=["available_at", "id"], name="pgsnoop_event_due")]


searchable_text = cast(models.TextField, SearchDocument._meta.get_field("searchable_text"))
searchable_text.register_lookup(TrigramWordSimilar)
searchable_text.register_lookup(TrigramStrictWordSimilar)
