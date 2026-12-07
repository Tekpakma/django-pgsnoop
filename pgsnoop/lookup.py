"""Fetch indexed objects by reference, under the same visibility rules as search.

Use it to show saved references, such as a user's favourites, with their current title and
metadata. References the user may no longer see, or whose objects were deleted, are left out.
"""

from collections.abc import Iterable
from dataclasses import replace

from asgiref.sync import sync_to_async
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db import OperationalError, connections
from django.db.models import Q
from psycopg.errors import QueryCanceled

from .authorization import (
    aresolve_scopes,
    authorized_documents,
    checked_queryset,
    query_cancelled,
    resolve_scopes,
)
from .engine import Messages, _perform, client_side_binding
from .models import SearchDocument
from .statements import values_statement
from .types import LookupTimeout, SearchContext, SearchResult

MAX_REFERENCES = 200


def _references(registry, references):
    """Group (model or "app.model" label, object ID) pairs by registered model."""
    labels = {model._meta.label_lower: model for model in registry.indexes}
    wanted: dict = {}
    order = []
    for number, (model, object_id) in enumerate(references, 1):
        if number > MAX_REFERENCES:
            raise ValueError(f"Look up at most {MAX_REFERENCES} references at once.")
        model = labels.get(model.lower()) if isinstance(model, str) else model
        if model is None or model not in registry.indexes:
            continue
        key = (model._meta.label_lower, str(object_id))
        if key not in order:
            order.append(key)
            wanted.setdefault(model, []).append(str(object_id))
    return wanted, order


def _alias(using):
    using = using or getattr(settings, "PGSNOOP_SEARCH_ALIAS", "default")
    if connections[using].vendor != "postgresql":
        raise RuntimeError("pgsnoop requires PostgreSQL.")
    return using


def _sources(registry, wanted, using):
    return {model: registry.indexes[model].source_queryset(model, using) for model in wanted}


def _rows(registry, wanted, policies, using):
    scopes = {}
    for model, policy in policies.items():
        scope = checked_queryset(policy, model, using)
        if not scope.query.is_empty():
            scopes[model] = (registry.indexes[model], scope)
    if not scopes:
        return None
    requested = Q(pk__in=[])
    for model in scopes:
        requested |= Q(content_type=model._meta.label_lower, object_id__in=wanted[model])
    documents = SearchDocument.objects.using(using).filter(requested)
    return authorized_documents(documents, scopes, {}).values(
        "content_type", "object_id", "title", "description", "metadata"
    )


def _results(registry, rows, order):
    models = {model._meta.label_lower: model for model in registry.indexes}
    found = {(row["content_type"], row["object_id"]): row for row in rows}
    results = []
    for key in order:
        row = found.get(key)
        if row is None:
            continue
        model = models[key[0]]
        index = registry.indexes[model]
        results.append(
            SearchResult(
                model=model,
                object_id=row["object_id"],
                title=row["title"],
                description=row["description"],
                metadata=row["metadata"],
                tier=0,
                score=0.0,
                group=index.group or key[0],
                url=index.url_for(row["object_id"]),
            )
        )
    return results


def _read(rows, using):
    statement = values_statement(rows)
    if statement is None:
        return []
    timeout_ms = getattr(settings, "PGSNOOP_LOOKUP_TIMEOUT_MS", 100)
    if type(timeout_ms) is not int or not 1 <= timeout_ms <= 2**31 - 1:
        raise ImproperlyConfigured(
            "PGSNOOP_LOOKUP_TIMEOUT_MS must be a positive PostgreSQL timeout."
        )
    connection = connections[using]
    combined = (
        not connection.in_atomic_block
        and connection.get_autocommit()
        and client_side_binding(connection.settings_dict)
    )
    # Reuse the search runner's capped timeout and savepoint isolation for a single read.
    hits = _perform(
        replace(statement, optional_timeout_ms=timeout_ms),
        connection,
        Messages() if combined else None,
    )
    if hits is None:
        raise LookupTimeout("Search reference lookup timed out.")
    return hits


def lookup(
    registry, references: Iterable, context: SearchContext, using=None
) -> list[SearchResult]:
    wanted, order = _references(registry, references)
    if not order:
        return []
    using = _alias(using)
    sources = _sources(registry, wanted, using)
    try:
        policies = resolve_scopes(registry, sources, context, using)
    except (OperationalError, QueryCanceled) as error:
        if not query_cancelled(error):
            raise
        raise LookupTimeout("Search reference lookup policy timed out.") from error
    rows = _rows(registry, wanted, policies, using)
    return [] if rows is None else _results(registry, _read(rows, using), order)


async def alookup(
    registry, references: Iterable, context: SearchContext, using=None
) -> list[SearchResult]:
    wanted, order = _references(registry, references)
    if not order:
        return []
    using = _alias(using)
    sources = _sources(registry, wanted, using)
    try:
        policies = await aresolve_scopes(registry, sources, context, using, thread_bound=True)
    except (OperationalError, QueryCanceled) as error:
        if not query_cancelled(error):
            raise
        raise LookupTimeout("Search reference lookup policy timed out.") from error
    rows = _rows(registry, wanted, policies, using)
    return (
        [] if rows is None else _results(registry, await sync_to_async(_read)(rows, using), order)
    )
