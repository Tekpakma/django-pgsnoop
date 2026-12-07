import json
import logging
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import timedelta
from time import monotonic

from django.db import DEFAULT_DB_ALIAS, connections, transaction
from django.db.models import Model
from django.db.models.functions import Now

from . import RenderedDocument, SearchRegistry, search
from .fields import KeywordField
from .indexing import definition
from .models import OutboxEvent, RelatedEvent
from .trigger_sql import (
    CHANNEL,
    DOCUMENT,
    KEYWORD,
    OUTBOX,
    RELATED,
    document_update_sql,
    enqueue_sql,
    expand_sql,
    literal,
    vector_sql,
)

logger = logging.getLogger("pgsnoop")

# Related events one statement expands per dependency path. Each can reach many roots.
EXPAND_LIMIT = 1000


@dataclass(frozen=True, slots=True)
class BatchResult:
    """Events published, events that failed and will be retried, and related changes
    expanded to root events, in one worker batch or, from `drain()`, in total."""

    processed: int
    failed: int
    expanded: int = 0


@dataclass(frozen=True, slots=True)
class OutboxLag:
    """Work waiting for the workers: root events due now, related changes not yet expanded,
    and the age in seconds of the oldest of them since it was queued, or None."""

    due: int
    related: int
    oldest_seconds: float | None


def enqueue(
    model: type[Model], object_ids: Iterable[object], *, using: str = DEFAULT_DB_ALIAS
) -> None:
    """Capture a bounded set of IDs on the same connection as the source mutation.
    Listening workers are notified when the transaction commits."""
    ids = list({str(pk) for pk in object_ids})
    if ids:
        with connections[using].cursor() as cursor:
            queued = enqueue_sql(literal(model._meta.label_lower), "SELECT unnest(%s::text[])")
            cursor.execute(
                f"WITH queued AS ({queued} RETURNING 1) "
                "SELECT pg_notify(%s, '') FROM (SELECT FROM queued LIMIT 1) AS found",
                [ids, CHANNEL],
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


def _expand(using, indexes):
    """Queue the roots that reach committed related changes and consume those changes."""
    queue = RelatedEvent.objects.using(using).filter(content_type__in=indexes)
    if not queue.exists():
        return 0
    expanded = 0
    specs = {label: definition(model, index) for label, (model, index) in indexes.items()}
    for spec in specs.values():
        for path in spec.relations:
            with transaction.atomic(using=using), connections[using].cursor() as cursor:
                cursor.execute(expand_sql(spec, path, using), [EXPAND_LIMIT])
                expanded += cursor.fetchone()[0]
    if not expanded:
        # Paths an index no longer declares, queued by triggers not yet regenerated.
        for label, spec in specs.items():
            queue.filter(content_type=label).exclude(relation__in=list(spec.relations)).delete()
    return expanded


def process_batch(
    *,
    using: str = DEFAULT_DB_ALIAS,
    batch_size: int = 100,
    registry: SearchRegistry = search,
    content_types: set[str] | None = None,
    max_event_id: int | None = None,
) -> BatchResult:
    """Expand committed related changes to root events, then claim a batch of root events
    with row locks and publish and acknowledge each revision atomically."""
    if not 1 <= batch_size <= 1000:
        raise ValueError("batch_size must be between 1 and 1000.")
    indexes = {
        model._meta.label_lower: (model, index)
        for model, index in registry.indexes.items()
        if index.synchronization == "outbox"
        and (content_types is None or model._meta.label_lower in content_types)
    }
    expanded = _expand(using, indexes)
    queue = OutboxEvent.objects.using(using)
    due = queue.filter(available_at__lte=Now(), content_type__in=indexes)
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
    return BatchResult(processed, failed, expanded)


def drain(
    *,
    using: str = DEFAULT_DB_ALIAS,
    max_seconds: float | None = None,
    batch_size: int = 100,
    max_batches: int | None = None,
    registry: SearchRegistry = search,
    content_types: set[str] | None = None,
) -> BatchResult:
    """Run `process_batch()` until nothing is due, `max_seconds` have passed or
    `max_batches` ran, and return the totals. A batch that started runs to its end.

    Call it from any scheduler, such as cron or a task queue, outside a transaction.
    """
    deadline = None if max_seconds is None else monotonic() + max_seconds
    processed = failed = expanded = batches = 0
    while True:
        batch = process_batch(
            using=using, batch_size=batch_size, registry=registry, content_types=content_types
        )
        processed += batch.processed
        failed += batch.failed
        expanded += batch.expanded
        batches += 1
        if (
            not (batch.processed or batch.failed or batch.expanded)
            or (max_batches is not None and batches >= max_batches)
            or (deadline is not None and monotonic() >= deadline)
        ):
            return BatchResult(processed, failed, expanded)


def lag(*, using: str = DEFAULT_DB_ALIAS, registry: SearchRegistry = search) -> OutboxLag:
    """Report how far the outbox indexes lag behind their sources, for monitoring."""
    labels = [
        model._meta.label_lower
        for model, index in registry.indexes.items()
        if index.synchronization == "outbox"
    ]
    with connections[using].cursor() as cursor:
        cursor.execute(
            f"""
            SELECT
                (SELECT count(*) FROM {OUTBOX} WHERE content_type = ANY (%(labels)s)
                   AND available_at <= statement_timestamp()),
                (SELECT count(*) FROM {RELATED} WHERE content_type = ANY (%(labels)s)),
                extract(epoch FROM statement_timestamp() - least(
                    (SELECT min(queued_at) FROM {OUTBOX} WHERE content_type = ANY (%(labels)s)
                       AND available_at <= statement_timestamp()),
                    (SELECT min(queued_at) FROM {RELATED}
                     WHERE content_type = ANY (%(labels)s))))
            """,
            {"labels": labels},
        )
        due, related, age = cursor.fetchone()
    return OutboxLag(due, related, None if age is None else max(0.0, float(age)))
