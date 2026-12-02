"""Fetch indexed objects by reference, under the same visibility rules as search.

Use it to show saved references, such as a user's favourites, with their current title and
metadata. References the user may no longer see, or whose objects were deleted, are left out.
"""

from collections.abc import Iterable

from django.conf import settings
from django.db import connections
from django.db.models import Q

from .authorization import authorized_documents, checked_queryset
from .models import SearchDocument
from .types import SearchContext, SearchResult

MAX_REFERENCES = 200


def _references(registry, references):
    """Group (model or "app.model" label, object ID) pairs by registered model."""
    labels = {model._meta.label_lower: model for model in registry.indexes}
    wanted: dict = {}
    order = []
    for model, object_id in references:
        model = labels.get(model.lower()) if isinstance(model, str) else model
        if model not in registry.indexes:
            continue
        key = (model._meta.label_lower, str(object_id))
        if key not in order:
            order.append(key)
            wanted.setdefault(model, []).append(str(object_id))
    if len(order) > MAX_REFERENCES:
        raise ValueError(f"Look up at most {MAX_REFERENCES} references at once.")
    return wanted, order


def _alias(using):
    using = using or getattr(settings, "PGSNOOP_SEARCH_ALIAS", "default")
    if connections[using].vendor != "postgresql":
        raise RuntimeError("pgsnoop requires PostgreSQL.")
    return using


def _sources(wanted, using):
    return {model: model._base_manager.using(using).all() for model in wanted}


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


def lookup(
    registry, references: Iterable, context: SearchContext, using=None
) -> list[SearchResult]:
    wanted, order = _references(registry, references)
    if not order:
        return []
    using = _alias(using)
    sources = _sources(wanted, using)
    policies = {
        model: registry.indexes[model].scope_queryset(source, context)
        for model, source in sources.items()
    }
    rows = _rows(registry, wanted, policies, using)
    return [] if rows is None else _results(registry, list(rows), order)


async def alookup(
    registry, references: Iterable, context: SearchContext, using=None
) -> list[SearchResult]:
    wanted, order = _references(registry, references)
    if not order:
        return []
    using = _alias(using)
    sources = _sources(wanted, using)
    policies = {
        model: await registry.indexes[model].ascope_queryset(source, context)
        for model, source in sources.items()
    }
    rows = _rows(registry, wanted, policies, using)
    return [] if rows is None else _results(registry, [row async for row in rows], order)
