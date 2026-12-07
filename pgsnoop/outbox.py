import json
import logging
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import timedelta

from django.db import DEFAULT_DB_ALIAS, connections, transaction
from django.db.models import Model
from django.db.models.functions import Now

from . import RenderedDocument, SearchRegistry, search
from .fields import KeywordField
from .models import OutboxEvent
from .trigger_sql import DOCUMENT, KEYWORD, document_update_sql, enqueue_sql, literal, vector_sql

logger = logging.getLogger("pgsnoop")


@dataclass(frozen=True, slots=True)
class BatchResult:
    """Events published and events that failed and will be retried, in one worker batch."""

    processed: int
    failed: int


def enqueue(
    model: type[Model], object_ids: Iterable[object], *, using: str = DEFAULT_DB_ALIAS
) -> None:
    """Capture a bounded set of IDs on the same connection as the source mutation."""
    ids = list({str(pk) for pk in object_ids})
    if ids:
        with connections[using].cursor() as cursor:
            cursor.execute(
                enqueue_sql(literal(model._meta.label_lower), "SELECT unnest(%s::text[])"),
                [ids],
            )


def _write_document(cursor, event, index, rendered):
    fields = index.fields()
    values = {}
    weights = []
    keywords = []
    for number, (name, field) in enumerate(fields.items()):
        alias = f"field_{number}"
        value = rendered.values.get(name)
        if value is not None and not isinstance(value, str):
            raise TypeError("Rendered search values must be strings or None.")
        values[name] = (alias, value or "")
        weights.append((alias, field.weight))
        if isinstance(field, KeywordField):
            keywords.append((value or "", field.boost))
    projections = ", ".join(f"%s::text AS {alias}" for alias, _ in values.values())
    description = values["description"][0] if "description" in values else "''"
    searchable_text = ", ".join(alias for alias, _ in values.values())
    cursor.execute(
        f"""
        INSERT INTO {DOCUMENT} AS indexed
            (content_type, object_id, title, description, searchable_text, vector,
             metadata, schema_version, revision)
        SELECT %s, %s, {values["title"][0]}, {description}, left(concat_ws(' ', {searchable_text}), 16384),
               {vector_sql(weights)}, %s::jsonb, %s, 1
        FROM (SELECT {projections}) AS fields
        {document_update_sql()}
    """,
        [
            event.content_type,
            event.object_id,
            json.dumps(dict(rendered.metadata), allow_nan=False),
            index.schema_version,
            *(value for _, value in values.values()),
        ],
    )
    cursor.execute(
        f"""
        DELETE FROM {KEYWORD} keyword USING {DOCUMENT} indexed
        WHERE keyword.document_id = indexed.id
          AND indexed.content_type = %s AND indexed.object_id = %s
    """,
        [event.content_type, event.object_id],
    )
    if keywords:
        values_sql = ", ".join(
            '(left(lower(%s::text), 512) COLLATE "C", %s::smallint)' for _ in keywords
        )
        cursor.execute(
            f"""
            INSERT INTO {KEYWORD} (document_id, value, boost)
            SELECT indexed.id, tokens.value, max(tokens.boost)
            FROM {DOCUMENT} indexed
            CROSS JOIN LATERAL (VALUES {values_sql}) AS tokens(value, boost)
            WHERE indexed.content_type = %s AND indexed.object_id = %s AND tokens.value <> ''
            GROUP BY indexed.id, tokens.value
        """,
            [*(part for pair in keywords for part in pair), event.content_type, event.object_id],
        )


def _process_event(event, using, indexes):
    model, index = indexes[event.content_type]
    source = model._base_manager.using(using)
    if index.dependencies:
        source = source.select_related(*index.dependencies)
    instance = source.filter(pk=event.object_id).first()
    with connections[using].cursor() as cursor:
        if instance is None:
            cursor.execute(
                f"DELETE FROM {DOCUMENT} WHERE content_type = %s AND object_id = %s",
                [event.content_type, event.object_id],
            )
        else:
            rendered = index.render(instance)
            if not isinstance(rendered, RenderedDocument):
                raise TypeError("An outbox renderer must return RenderedDocument.")
            _write_document(cursor, event, index, rendered)


def process_batch(
    *,
    using: str = DEFAULT_DB_ALIAS,
    batch_size: int = 100,
    registry: SearchRegistry = search,
    content_types: set[str] | None = None,
    max_event_id: int | None = None,
) -> BatchResult:
    """Claim a batch with row locks and publish and acknowledge each revision atomically."""
    if not 1 <= batch_size <= 1000:
        raise ValueError("batch_size must be between 1 and 1000.")
    indexes = {
        model._meta.label_lower: (model, index)
        for model, index in registry.indexes.items()
        if index.synchronization == "outbox"
    }
    queue = OutboxEvent.objects.using(using)
    due = queue.filter(available_at__lte=Now(), content_type__in=indexes)
    if content_types is not None:
        due = due.filter(content_type__in=content_types)
    if max_event_id is not None:
        due = due.filter(pk__lte=max_event_id)
    processed = failed = 0
    with transaction.atomic(using=using):
        for event in due.select_for_update(skip_locked=True).order_by("available_at", "id")[
            :batch_size
        ]:
            revision = queue.filter(pk=event.pk, revision=event.revision)
            try:
                with transaction.atomic(using=using):
                    _process_event(event, using, indexes)
                    deleted, _ = revision.delete()
                    if deleted != 1:
                        raise RuntimeError("The outbox revision changed during processing.")
            except Exception as error:
                delay = min(3600, 2 ** min(event.attempts + 1, 12))
                logger.warning(
                    "Indexing %s %s failed (attempt %d); retrying in %d s.",
                    event.content_type,
                    event.object_id,
                    event.attempts + 1,
                    delay,
                    exc_info=True,
                )
                revision.update(
                    attempts=event.attempts + 1,
                    available_at=Now() + timedelta(seconds=delay),
                    last_error=type(error).__name__[:128],
                )
                failed += 1
            else:
                processed += 1
    return BatchResult(processed, failed)
