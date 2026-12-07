from dataclasses import dataclass

from django.db import DEFAULT_DB_ALIAS, connections, transaction
from django.db.models import Exists, Model, OuterRef, TextField
from django.db.models.functions import Cast

from .indexing import definition
from .models import OutboxEvent, SearchDocument
from .outbox import enqueue
from .registry import SearchIndex
from .trigger_sql import RELATION_LOCK, names, quote


@dataclass(frozen=True, slots=True)
class RefreshResult:
    source_rows: int
    orphan_candidates: int


def _pages(queryset, key, batch_size):
    last = None
    upper = queryset.order_by(f"-{key}").values_list(key, flat=True).first()
    if upper is None:
        return
    queryset = queryset.filter(**{f"{key}__lte": upper}).order_by(key)
    while True:
        page = queryset if last is None else queryset.filter(**{f"{key}__gt": last})
        ids = list(page.values_list(key, flat=True)[:batch_size])
        if not ids:
            break
        yield ids
        last = ids[-1]


def refresh_index(
    model: type[Model],
    index: SearchIndex,
    *,
    using: str = DEFAULT_DB_ALIAS,
    batch_size: int = 500,
    full: bool = False,
) -> RefreshResult:
    """Repair missing, obsolete and orphaned entries, or refresh every live document."""
    if not 1 <= batch_size <= 10000:
        raise ValueError("batch_size must be between 1 and 10000.")
    spec = definition(model, index)
    source = model._base_manager.using(using)
    label = model._meta.label_lower
    documents = SearchDocument.objects.using(using).filter(content_type=label)
    connection = connections[using]
    is_sql = index.synchronization == "trigger"
    if connection.in_atomic_block:
        raise RuntimeError("Run index maintenance outside an existing transaction.")

    with connection.cursor() as cursor:
        cursor.execute("SHOW transaction_isolation")
        if cursor.fetchone()[0] != "read committed":
            raise RuntimeError("Index maintenance requires READ COMMITTED isolation.")

    def lock_relations(cursor):
        # Outbox writes queue events instead of rendering, so they need no serialization.
        if spec.relations and is_sql:
            cursor.execute("SELECT pg_advisory_xact_lock(%s)", [RELATION_LOCK])

    def synchronize(ids, cursor):
        if not is_sql:
            # Objects already queued are pending anyway; enqueueing them again would reset
            # the retry backoff of events that keep failing on every reconcile run.
            queued = set(
                OutboxEvent.objects.using(using)
                .filter(content_type=label, object_id__in=[str(pk) for pk in ids])
                .values_list("object_id", flat=True)
            )
            ids = [pk for pk in ids if str(pk) not in queued]
        if not ids:
            return
        if is_sql:
            cursor.execute(
                f"SELECT {quote(names(model) + '_sync')}(%s::text[])", [list(map(str, ids))]
            )
        else:
            enqueue(model, ids, using=using)

    refreshed = orphans = 0
    candidates = source.all()
    if not full:
        current_document = documents.filter(
            object_id=Cast(OuterRef("pk"), TextField()),
            schema_version=index.schema_version,
        )
        candidates = candidates.filter(~Exists(current_document))
    for ids in _pages(candidates, "pk", batch_size):
        with transaction.atomic(using=using), connection.cursor() as cursor:
            lock_relations(cursor)
            page = source.filter(pk__in=ids).order_by("pk")
            if is_sql:
                page = page.select_for_update()
            present = list(page.values_list("pk", flat=True))
            synchronize(present, cursor)
            refreshed += len(present)
    for ids in _pages(documents, "pk", batch_size):
        with transaction.atomic(using=using), connection.cursor() as cursor:
            lock_relations(cursor)
            page = documents.filter(pk__in=ids).order_by("pk")
            if is_sql:
                page = page.select_for_update()
            by_object = {
                model._meta.pk.to_python(row): row
                for row in page.values_list("object_id", flat=True)
            }
            current = set(source.filter(pk__in=list(by_object)).values_list("pk", flat=True))
            missing = [by_object[pk] for pk in by_object.keys() - current]
            synchronize(missing, cursor)
            orphans += len(missing)
    return RefreshResult(refreshed, orphans)
