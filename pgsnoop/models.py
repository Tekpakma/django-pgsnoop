from typing import cast

from django.contrib.postgres.fields import ArrayField
from django.contrib.postgres.indexes import GinIndex
from django.contrib.postgres.lookups import TrigramStrictWordSimilar, TrigramWordSimilar
from django.contrib.postgres.search import SearchVectorField
from django.db import models
from django.db.models import Lookup, Value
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
    # Namespaced keys of indexes that declare AccessKey fields, e.g. {"group:12"}. Search
    # filters on them and confirms the final page against the live policy.
    access_keys = ArrayField(
        models.TextField(db_collation="C"),
        db_default=Value([], output_field=ArrayField(models.TextField(db_collation="C"))),
    )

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
            GinIndex(fields=["access_keys"], name="pgsnoop_access_gin"),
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


class RelatedEvent(models.Model):
    """A changed row on a dependency path, expanded to root events by the worker.

    `relation` is the path whose last foreign key references the row, and `object_id` the
    referenced key. Writers only append, so they never wait for each other or for a worker.
    """

    content_type = models.CharField(max_length=255, db_collation="C")
    relation = models.TextField(db_collation="C")
    object_id = models.TextField(db_collation="C")
    queued_at = models.DateTimeField(db_default=Now())

    class Meta:
        indexes = [
            models.Index(fields=["content_type", "relation", "id"], name="pgsnoop_related_due")
        ]


class PrefixRange(Lookup):
    """A prefix as a byte-order range on a key of at most 512 characters.

    LIKE derives its index range from a constant pattern only, so a generic plan of a
    prepared statement would scan the whole pattern index. Every key that starts with the
    prefix sorts at or below the prefix followed by 512 copies of the highest code point,
    and every other key sorts outside the range.
    """

    lookup_name = "pgsnoop_prefix"
    prepare_rhs = False

    def as_sql(self, compiler, connection):
        lhs, lhs_params = self.process_lhs(compiler, connection)
        rhs, rhs_params = self.process_rhs(compiler, connection)
        sql = f"({lhs} ~>=~ {rhs} AND {lhs} ~<=~ ({rhs} || repeat(chr(1114111), 512)))"
        return sql, (*lhs_params, *rhs_params) * 2


_searchable_text = cast(models.TextField, SearchDocument._meta.get_field("searchable_text"))
_searchable_text.register_lookup(TrigramWordSimilar)
_searchable_text.register_lookup(TrigramStrictWordSimilar)
cast(models.Field, SearchKeyword._meta.get_field("value")).register_lookup(PrefixRange)
_title_key = cast(models.GeneratedField, SearchDocument._meta.get_field("title_key"))
_title_key.register_lookup(PrefixRange)
cast(models.Field, _title_key.output_field).register_lookup(PrefixRange)
