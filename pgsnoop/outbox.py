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
# Rendered documents are published together in one transaction, at most this many, and
# after at most this long, so slow renderers neither delay visibility nor outlast leases.
PUBLISH_DOCUMENTS = 100
PUBLISH_SECONDS = 1.0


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


@dataclass(frozen=True, slots=True)
class _Claim:
    id: int
    content_type: str
    object_id: str
    revision: int
    attempts: int


@dataclass(frozen=True, slots=True)
class _Document:
    """A rendered event ready to publish: the values of the index's fields in declaration
    order, metadata as JSON and sorted access keys, or no values if the object is gone."""

    event: _Claim
    values: tuple[str, ...] | None
    metadata: str = "{}"
    access_keys: tuple[str, ...] = ()


def _write(cursor, label, index, documents):
    """Write the documents of one index in one statement and return the IDs of their events.

    Each document is upserted, or deleted if its object is gone, and its keywords get only
    the difference to what is stored. Documents whose event no longer has the claimed
    revision are skipped. The statement reads the events without locking them.
    """
    fields = index.fields()
    aliases = {name: f"field_{number}" for number, name in enumerate(fields)}
    columns = ", ".join(aliases.values())
    keywords = [
        f'(left(lower(document.{aliases[name]}), 512) COLLATE "C", {field.boost}::smallint)'
        for name, field in fields.items()
        if isinstance(field, KeywordField)
    ]
    content_type = literal(label)
    if keywords:
        desired = f"""
            SELECT document.document_id, token.value, max(token.boost) AS boost
            FROM documents document
            CROSS JOIN LATERAL (VALUES {", ".join(keywords)}) AS token(value, boost)
            WHERE token.value <> ''
            GROUP BY document.document_id, token.value
        """
        added = f""", added AS (
            INSERT INTO {KEYWORD} AS keyword (document_id, value, boost)
            SELECT document_id, value, boost FROM desired
            WHERE NOT EXISTS (
                SELECT FROM {KEYWORD} current
                WHERE current.document_id = desired.document_id
                  AND current.value = desired.value AND current.boost = desired.boost
            )
            ORDER BY document_id, value
            ON CONFLICT (document_id, value) DO UPDATE SET boost = EXCLUDED.boost
        )"""
    else:
        desired = "SELECT NULL::bigint AS document_id, NULL::text AS value WHERE false"
        added = ""
    cursor.execute(
        f"""
        WITH batch AS (
            SELECT batch.*
            FROM unnest(%s::bigint[], %s::bigint[], %s::text[], %s::boolean[], %s::text[],
                        %s::text[], {", ".join("%s::text[]" for _ in aliases)})
                AS batch(event_id, revision, object_id, deleted, metadata, access_keys,
                         {columns})
            JOIN {OUTBOX} queued ON queued.id = batch.event_id
                AND queued.revision = batch.revision
        ), removed AS (
            DELETE FROM {DOCUMENT} indexed USING batch
            WHERE batch.deleted AND indexed.content_type = {content_type}
              AND indexed.object_id = batch.object_id
        ), upserted AS (
            INSERT INTO {DOCUMENT} AS indexed
                (content_type, object_id, title, description, searchable_text, vector,
                 metadata, schema_version, revision, access_keys)
            SELECT {content_type}, object_id, {aliases["title"]},
                   {aliases.get("description", "''")},
                   left(concat_ws(' ', {columns}), 16384),
                   {vector_sql([(aliases[name], field.weight) for name, field in fields.items()])},
                   metadata::jsonb, {int(index.schema_version)}, 1,
                   ARRAY(SELECT key.value
                         FROM jsonb_array_elements_text(access_keys::jsonb)
                             WITH ORDINALITY AS key(value, position)
                         ORDER BY key.position)
            FROM batch WHERE NOT deleted
            ORDER BY object_id COLLATE "C"
            {document_update_sql(access=True)}
            RETURNING indexed.id, indexed.object_id
        ), documents AS (
            SELECT coalesce(upserted.id, existing.id) AS document_id, batch.*
            FROM batch
            LEFT JOIN upserted ON upserted.object_id = batch.object_id
            LEFT JOIN {DOCUMENT} existing ON existing.content_type = {content_type}
                AND existing.object_id = batch.object_id
            WHERE NOT batch.deleted AND coalesce(upserted.id, existing.id) IS NOT NULL
        ), desired AS ({desired}
        ), unwanted AS (
            DELETE FROM {KEYWORD} keyword USING documents document
            WHERE keyword.document_id = document.document_id
              AND NOT EXISTS (
                SELECT FROM desired
                WHERE desired.document_id = keyword.document_id
                  AND desired.value = keyword.value
              )
        ){added}
        SELECT event_id FROM batch
        """,
        [
            [document.event.id for document in documents],
            [document.event.revision for document in documents],
            [document.event.object_id for document in documents],
            [document.values is None for document in documents],
            [document.metadata for document in documents],
            [json.dumps(document.access_keys) for document in documents],
            *(
                [document.values[number] if document.values else "" for document in documents]
                for number in range(len(aliases))
            ),
        ],
    )
    return {row[0] for row in cursor.fetchall()}


def _acknowledge(cursor, events):
    """Delete the events that still have the claimed revision, locking each only if no
    writer holds it. Returns, per event ID, True when acknowledged, None when a writer held
    the event, and False when a newer revision replaced it or the event is gone."""
    cursor.execute(
        f"""
        WITH batch AS (
            SELECT * FROM unnest(%s::bigint[], %s::bigint[]) AS batch(id, revision)
        ), current AS (
            SELECT queued.id, queued.revision FROM {OUTBOX} queued
            WHERE queued.id IN (SELECT id FROM batch) FOR UPDATE SKIP LOCKED
        ), acknowledged AS (
            DELETE FROM {OUTBOX} queued USING current, batch
            WHERE queued.id = current.id AND batch.id = current.id
              AND batch.revision = current.revision
            RETURNING queued.id
        )
        SELECT batch.id, current.id IS NOT NULL, acknowledged.id IS NOT NULL,
               EXISTS (SELECT FROM {OUTBOX} queued WHERE queued.id = batch.id)
        FROM batch
        LEFT JOIN current ON current.id = batch.id
        LEFT JOIN acknowledged ON acknowledged.id = batch.id
        """,
        [[event.id for event in events], [event.revision for event in events]],
    )
    return {
        event_id: True if acknowledged else None if exists and not locked else False
        for event_id, locked, acknowledged, exists in cursor.fetchall()
    }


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


def _load(events, using, indexes):
    """Read the objects of claimed events with one query per model, through the queryset
    rendering uses. Returns the instance, or None for a deleted object, by event ID, and
    the events whose object could not be read with their errors."""
    loaded: dict[int, Model | None] = {}
    failures = []
    by_label: dict[str, list[_Claim]] = {}
    for event in events:
        by_label.setdefault(event.content_type, []).append(event)
    for label, group in by_label.items():
        model, index = indexes[label]
        keys = {}
        for event in group:
            try:
                # As filter(pk=...) prepares the ID, so a malformed ID fails as it always did.
                keys[event.id] = model._meta.pk.get_prep_value(event.object_id)
            except Exception as error:
                failures.append((event, error))
        if not keys:
            continue
        source = model._base_manager.using(using)
        if index.dependencies:
            source = source.select_related(*index.dependencies)
        try:
            # Keep a failure from breaking a caller's transaction.
            with _savepoint(using):
                instances = {
                    instance.pk: instance
                    for instance in source.filter(pk__in=list(set(keys.values()))).order_by()
                }
        except Exception as error:
            failures += [(event, error) for event in group if event.id in keys]
            continue
        loaded.update((event_id, instances.get(key)) for event_id, key in keys.items())
    return loaded, failures


def _render(event, index, instance):
    """Render a loaded object and its access keys into a document ready to publish, or a
    deletion when the object no longer exists."""
    if instance is None:
        return _Document(event, None)
    rendered = index.render(instance)
    if not isinstance(rendered, RenderedDocument):
        raise TypeError("An outbox renderer must return RenderedDocument.")
    values = []
    for name in index.fields():
        value = rendered.values.get(name)
        if value is not None and not isinstance(value, str):
            raise TypeError("Rendered search values must be strings or None.")
        values.append(value or "")
    return _Document(
        event,
        tuple(values),
        json.dumps(dict(rendered.metadata), allow_nan=False),
        tuple(_access_keys(index, instance)),
    )


def _publish(using, indexes, documents):
    """Publish rendered documents and acknowledge their events in one transaction, each
    only if its revision is still the claimed one.

    The documents are written first; the events are locked only by the last statement,
    right before commit, and only if no writer holds them, so a writer never waits for
    more than that statement. If any written document cannot be acknowledged, the
    transaction rolls back and the acknowledged ones are published again without it.
    Returns the published documents, those a writer held, and those a newer revision
    replaced.
    """
    held: list[_Document] = []
    replaced: list[_Document] = []
    while documents:
        with transaction.atomic(using=using), connections[using].cursor() as cursor:
            written = set()
            for label in sorted({document.event.content_type for document in documents}):
                group = [d for d in documents if d.event.content_type == label]
                written |= _write(cursor, label, indexes[label][1], group)
            replaced += [d for d in documents if d.event.id not in written]
            documents = [d for d in documents if d.event.id in written]
            outcome = _acknowledge(cursor, [d.event for d in documents]) if documents else {}
            if all(outcome.values()):
                return documents, held, replaced
            transaction.set_rollback(True, using=using)
        held += [d for d in documents if outcome[d.event.id] is None]
        replaced += [d for d in documents if outcome[d.event.id] is False]
        documents = [d for d in documents if outcome[d.event.id]]
    return [], held, replaced


def _publish_isolated(using, indexes, documents):
    """`_publish()` the documents together; if that fails, for example on one document's
    data, publish each on its own so that only the failing ones are retried later.
    Returns the published, held and replaced documents and the number that failed."""
    if len(documents) > 1:
        try:
            return (*_publish(using, indexes, documents), 0)
        except Exception:
            # Nothing was committed: the transaction rolled back as a whole.
            pass
    published: list[_Document] = []
    held: list[_Document] = []
    replaced: list[_Document] = []
    failed = 0
    for document in documents:
        try:
            outcome = _publish(using, indexes, [document])
        except Exception as error:
            _fail(document.event, using, error)
            failed += 1
            continue
        for total, part in zip((published, held, replaced), outcome):
            total += part
    return published, held, replaced, failed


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
    events, read their objects with one query per model, render each, and publish the
    documents in groups, each only if its revision is still current."""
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
    claims = _claim(using, list(indexes), batch_size, max_event_id)
    loaded, unreadable = _load(claims, using, indexes)
    for event, error in unreadable:
        _fail(event, using, error)
        failed += 1
    busy: list[_Document] = []
    pending: list[_Document] = []
    since = monotonic()

    def publish():
        nonlocal processed, failed, superseded, since
        published, held, replaced, errors = _publish_isolated(using, indexes, pending)
        processed += len(published)
        # A writer holds the row: it replaces the revision or rolls back meanwhile.
        busy.extend(held)
        superseded += len(replaced)
        failed += errors
        pending.clear()
        since = monotonic()

    for event in claims:
        if event.id not in loaded:
            continue
        try:
            # Renderers may query; keep a failure from breaking a caller's transaction.
            with _savepoint(using):
                document = _render(event, indexes[event.content_type][1], loaded[event.id])
        except Exception as error:
            _fail(event, using, error)
            failed += 1
            continue
        pending.append(document)
        if len(pending) >= PUBLISH_DOCUMENTS or monotonic() - since >= PUBLISH_SECONDS:
            publish()
    if pending:
        publish()
    if busy:
        # Still held: the writer's commit makes the event due; after a rollback, the lease.
        published, held, replaced, errors = _publish_isolated(using, indexes, busy)
        processed += len(published)
        superseded += len(held) + len(replaced)
        failed += errors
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
