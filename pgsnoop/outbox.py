import json
import logging
from collections.abc import Iterable
from contextlib import nullcontext
from dataclasses import dataclass
from time import monotonic

from django.db import DEFAULT_DB_ALIAS, connections, transaction
from django.db.models import Model

from . import RenderedDocument, SearchRegistry, search
from .fields import KeywordField
from .indexing import definition
from .models import RelatedEvent
from .trigger_sql import (
    CHANNEL,
    DOCUMENT,
    KEYWORD,
    NOTIFY_ENABLED,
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
# A claimed event is due again after this long, in case its worker died. Renders that take
# longer may be repeated by another worker, but only the current revision is published.
LEASE_SECONDS = 60


@dataclass(frozen=True, slots=True)
class BatchResult:
    """Events published, events that failed and will be retried, related changes expanded
    to root events, and claimed revisions a newer write replaced before they were
    published, in one worker batch or, from `drain()`, in total."""

    processed: int
    failed: int
    expanded: int = 0
    superseded: int = 0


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
                "SELECT pg_notify(%s, '') FROM (SELECT FROM queued LIMIT 1) AS found "
                f"WHERE {NOTIFY_ENABLED}",
                [ids, CHANNEL],
            )


def _write_document(cursor, event, index, rendered, access_keys):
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
             metadata, schema_version, revision, access_keys)
        SELECT %s, %s, {values["title"][0]}, {description}, left(concat_ws(' ', {searchable_text}), 16384),
               {vector_sql(weights)}, %s::jsonb, %s, 1, %s::text[]
        FROM (SELECT {projections}) AS fields
        {document_update_sql(access=True)}
    """,
        [
            event.content_type,
            event.object_id,
            json.dumps(dict(rendered.metadata), allow_nan=False),
            index.schema_version,
            access_keys,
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


def _savepoint(using):
    connection = connections[using]
    return transaction.atomic(using=using) if connection.in_atomic_block else nullcontext()


def _attribute(instance, source):
    value = instance
    for part in source.split("__"):
        if value is None:
            return None
        value = getattr(value, part)
    return value


def _access_keys(index, instance):
    """The declared access keys of an instance, sorted like the trigger SQL sorts them."""
    keys = set()
    for name, field in index.access_key_fields().items():
        for source in field.sources:
            value = _attribute(instance, source)
            if value is not None:
                keys.add(f"{field.namespace or name}:{value}")
    return sorted(keys)


def _render(event, using, indexes):
    """Render the current state of an event's object and its access keys, or None when the
    object no longer exists."""
    model, index = indexes[event.content_type]
    source = model._base_manager.using(using)
    if index.dependencies:
        source = source.select_related(*index.dependencies)
    instance = source.filter(pk=event.object_id).first()
    if instance is None:
        return None
    rendered = index.render(instance)
    if not isinstance(rendered, RenderedDocument):
        raise TypeError("An outbox renderer must return RenderedDocument.")
    return rendered, _access_keys(index, instance)


def _publish(event, using, indexes, rendered):
    """Publish a rendered revision and acknowledge it, if it is still the current one.

    The event row is locked only by the last statement, right before commit, and only if no
    writer holds it, so a writer never waits for more than that statement. Returns True when
    published, False when a newer revision replaced it, and None when a writer held the row.
    """
    with transaction.atomic(using=using), connections[using].cursor() as cursor:
        if rendered is None:
            cursor.execute(
                f"DELETE FROM {DOCUMENT} WHERE content_type = %s AND object_id = %s",
                [event.content_type, event.object_id],
            )
        else:
            _write_document(cursor, event, indexes[event.content_type][1], *rendered)
        cursor.execute(
            f"""
            WITH current AS (
                SELECT id, revision FROM {OUTBOX} WHERE id = %s FOR UPDATE SKIP LOCKED
            ), acknowledged AS (
                DELETE FROM {OUTBOX} queued USING current
                WHERE queued.id = current.id AND current.revision = %s
                RETURNING 1
            )
            SELECT (SELECT count(*) FROM current), (SELECT count(*) FROM acknowledged),
                   EXISTS (SELECT FROM {OUTBOX} WHERE id = %s)
            """,
            [event.id, event.revision, event.id],
        )
        locked, acknowledged, exists = cursor.fetchone()
        if acknowledged:
            return True
        transaction.set_rollback(True, using=using)
        return None if exists and not locked else False


def _fail(event, using, error):
    delay = min(3600, 2 ** min(event.attempts + 1, 12))
    logger.warning(
        "Indexing %s %s failed (attempt %d); retrying in %d s.",
        event.content_type,
        event.object_id,
        event.attempts + 1,
        delay,
        exc_info=True,
    )
    # A writer that holds or bumped the revision has made it due again already.
    with connections[using].cursor() as cursor:
        cursor.execute(
            f"""
            UPDATE {OUTBOX} SET attempts = %s,
                available_at = statement_timestamp() + %s * interval '1 second',
                last_error = %s
            WHERE id IN (
                SELECT id FROM {OUTBOX} WHERE id = %s AND revision = %s FOR UPDATE SKIP LOCKED
            )
            """,
            [event.attempts + 1, delay, type(error).__name__[:128], event.id, event.revision],
        )


@dataclass(frozen=True, slots=True)
class _Claim:
    id: int
    content_type: str
    object_id: str
    revision: int
    attempts: int


def _claim(using, labels, batch_size, max_event_id):
    """Lease due events in one short statement; no row lock outlives it."""
    with connections[using].cursor() as cursor:
        cursor.execute(
            f"""
            UPDATE {OUTBOX} queued
            SET available_at = statement_timestamp() + %s * interval '1 second'
            WHERE queued.id IN (
                SELECT id FROM {OUTBOX}
                WHERE available_at <= statement_timestamp() AND content_type = ANY (%s)
                  AND id <= %s
                ORDER BY available_at, id LIMIT %s FOR UPDATE SKIP LOCKED
            )
            RETURNING queued.id, queued.content_type, queued.object_id, queued.revision,
                      queued.attempts
            """,
            [LEASE_SECONDS, labels, max_event_id or 2**63 - 1, batch_size],
        )
        return sorted((_Claim(*row) for row in cursor.fetchall()), key=lambda claim: claim.id)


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
    """Expand committed related changes to root events, then lease a batch of due root
    events, render each and publish it only if its revision is still current."""
    if not 1 <= batch_size <= 1000:
        raise ValueError("batch_size must be between 1 and 1000.")
    indexes = {
        model._meta.label_lower: (model, index)
        for model, index in registry.indexes.items()
        if index.synchronization == "outbox"
        and (content_types is None or model._meta.label_lower in content_types)
    }
    expanded = _expand(using, indexes)
    processed = failed = superseded = 0
    busy = []
    for event in _claim(using, list(indexes), batch_size, max_event_id):
        try:
            # Renderers may query; keep a failure from breaking a caller's transaction.
            with _savepoint(using):
                rendered = _render(event, using, indexes)
            published = _publish(event, using, indexes, rendered)
        except Exception as error:
            _fail(event, using, error)
            failed += 1
            continue
        if published is None:
            # A writer holds the row: it replaces the revision or rolls back meanwhile.
            busy.append((event, rendered))
        elif published:
            processed += 1
        else:
            superseded += 1
    for event, rendered in busy:
        # Still held: the writer's commit makes the event due; after a rollback, the lease.
        if _publish(event, using, indexes, rendered):
            processed += 1
        else:
            superseded += 1
    return BatchResult(processed, failed, expanded, superseded)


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
    processed = failed = expanded = superseded = batches = 0
    while True:
        batch = process_batch(
            using=using, batch_size=batch_size, registry=registry, content_types=content_types
        )
        processed += batch.processed
        failed += batch.failed
        expanded += batch.expanded
        superseded += batch.superseded
        batches += 1
        if (
            not (batch.processed or batch.failed or batch.expanded or batch.superseded)
            or (max_batches is not None and batches >= max_batches)
            or (deadline is not None and monotonic() >= deadline)
        ):
            return BatchResult(processed, failed, expanded, superseded)


def lag(
    *,
    using: str = DEFAULT_DB_ALIAS,
    registry: SearchRegistry = search,
    content_types: set[str] | None = None,
) -> OutboxLag:
    """Report how far the outbox indexes, or those of `content_types`, lag behind their
    sources, for monitoring."""
    labels = [
        model._meta.label_lower
        for model, index in registry.indexes.items()
        if index.synchronization == "outbox"
        and (content_types is None or model._meta.label_lower in content_types)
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
