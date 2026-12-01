from collections import defaultdict
from contextlib import nullcontext
from dataclasses import replace
from itertools import islice
from math import isfinite
from time import monotonic

from django.conf import settings
from django.core.exceptions import EmptyResultSet
from django.db import OperationalError, connections, transaction
from django.db.models import Case, IntegerField, Q, Subquery, Value, When

from .authorization import authorized_documents, checked_queryset, compiled_filter
from .fields import MAX_FIELD_BOOST, KeywordField
from .models import SearchDocument
from .strategies import DEFAULT_STRATEGIES, IdentifierMatch
from .types import SearchOptions, SearchQueryInput, SearchResult


class _Budget:
    def __init__(self, connection, options, *, nested):
        self.connection = connection
        self.options = options
        self.end = monotonic() + options.timeout_ms / 1000
        # A statement can outlast the budget by the time since the timeout was last armed.
        # Re-arming costs a round trip, so keep the armed timeout within this tolerance.
        self.slack = min(options.timeout_ms / 10, 10) / 1000
        self.armed_at = 0.0
        self.previous: dict[str, str] = {}
        self.nested = nested
        self.started = False

    def set(self, settings, *, preserve=False, cap_timeout=False):
        if not settings:
            return
        with self.connection.cursor() as cursor:
            if preserve:
                expressions = ", ".join("current_setting(%s)" for _ in settings)
                cursor.execute(f"SELECT {expressions}", list(settings))
                self.previous.update(zip(settings, cursor.fetchone(), strict=True))
            current_timeout_ms = (
                "(extract(epoch FROM current_setting('statement_timeout')::interval) * 1000)::int"
            )
            timeout_cap = f"least(%s::int, nullif({current_timeout_ms}, 0))::text"
            expressions = ", ".join(
                f"set_config(%s, {timeout_cap if cap_timeout and name == 'statement_timeout' else '%s'}, true)"
                for name in settings
            )
            params = [part for pair in settings.items() for part in pair]
            cursor.execute(f"SELECT {expressions}", params)

    def arm(self):
        now = monotonic()
        remaining = int((self.end - now) * 1000)
        if remaining <= 0:
            return False
        if self.started and now - self.armed_at <= self.slack:
            return True
        self.armed_at = now
        changes = {"statement_timeout": str(remaining)}
        if not self.started:
            if self.options.work_mem_kb is not None:
                changes["work_mem"] = f"{self.options.work_mem_kb}kB"
            if self.options.jit is not None:
                changes["jit"] = "on" if self.options.jit else "off"
        self.set(changes, preserve=self.nested and not self.started, cap_timeout=True)
        self.started = True
        return True


def _provider_results(provider, query, context, limit):
    seen = set()
    for hit in islice(provider.search(query, context, limit=limit), limit):
        if hit.key in seen or not isfinite(hit.score):
            continue
        seen.add(hit.key)
        yield SearchResult(
            object_id=hit.key,
            title=hit.title,
            description=hit.description,
            group=hit.group or provider.key,
            score=hit.score,
            tier=provider.tier,
            url=hit.url,
            metadata=hit.metadata,
            provider=provider.key,
        )


def _sort_key(result, priorities):
    namespace = result.model._meta.label_lower if result.model else result.provider
    return (
        result.tier,
        -result.score,
        -priorities.get(result.model, 0),
        namespace,
        result.object_id,
    )


def _inputs(query, limit, options):
    options = options or SearchOptions(**getattr(settings, "PGSNOOP_OPTIONS", {}))
    if type(limit) is not int or not 1 <= limit <= options.max_limit:
        raise ValueError(f"limit must be between 1 and {options.max_limit}.")
    if len(query) > options.max_query_length or "\x00" in query:
        raise ValueError("Invalid search text length or content.")
    return query.strip(), options


def _hydrate(results, scopes, filters, using, budget):
    grouped = defaultdict(list)
    for result in results:
        if result.model:
            grouped[result.model].append(result.object_id)
    instances = {}
    for model, ids in grouped.items():
        if not budget.arm():
            return results
        _, scope = scopes[model]
        source = (
            model._base_manager.using(using)
            .filter(pk__in=ids)
            .filter(pk__in=Subquery(scope.values("pk")))
        )
        if model in filters:
            source = source.filter(pk__in=Subquery(filters[model].values("pk")))
        instances[model] = {str(instance.pk): instance for instance in source}
    return [
        replace(result, instance=instances[result.model][result.object_id])
        if result.model
        else result
        for result in results
        if not result.model or result.object_id in instances[result.model]
    ]


_RESULT_ORDER = ("-_score", "-_priority", "content_type", "object_id")


def _matching_rows(match, documents, priority, limit):
    return (
        documents.filter(match.predicate)
        .annotate(_score=match.score, _priority=priority)
        .order_by(*_RESULT_ORDER)
        .values(
            "content_type", "object_id", "title", "description", "metadata", "_score", "_priority"
        )
    )[:limit]


def _highest_prefix_rows(match, documents, scopes, filters, limit):
    # The score and model priority are constant within each branch. PostgreSQL can
    # walk the object ID index in the final tie order and stop after enough visible hits.
    # Only current schema versions are eligible, so a model must declare this boost.
    branches = [
        _matching_rows(
            match,
            authorized_documents(documents, {model: entry}, filters),
            Value(entry[0].priority),
            limit,
        )
        for model, entry in scopes.items()
        if any(
            isinstance(field, KeywordField) and field.boost == MAX_FIELD_BOOST
            for field in entry[0].fields().values()
        )
    ]
    if not branches:
        return ()
    first, *rest = branches
    return first.union(*rest, all=True).order_by(*_RESULT_ORDER)[:limit] if rest else first


def _results(rows, strategy, indexes):
    hits = []
    for row in rows:
        model, index = indexes[row["content_type"]]
        result = SearchResult(
            model=model,
            object_id=row["object_id"],
            title=row["title"],
            description=row["description"],
            metadata=row["metadata"],
            tier=strategy.tier,
            score=row["_score"],
            group=index.group or row["content_type"],
        )
        hits.append(result)
    return hits


def execute(
    registry,
    query,
    context,
    *,
    models,
    filters,
    limit,
    using,
    options,
    strategies,
    include_providers,
    hydrate,
    embedding,
):
    query, options = _inputs(query, limit, options)
    if not query:
        return []
    using = using or getattr(settings, "PGSNOOP_SEARCH_ALIAS", "default")
    connection = connections[using]
    if connection.vendor != "postgresql":
        raise RuntimeError("pgsnoop requires PostgreSQL.")
    filters = filters or {}
    model_list = registry.indexes if models is None else dict.fromkeys(models)
    scopes = {}
    for model in model_list:
        index = registry.indexes[model]
        source = model._base_manager.using(using).all()
        scope = checked_queryset(index.scope_queryset(source, context), model, using)
        if model in filters:
            checked_queryset(filters[model], model, using)
        if not scope.query.is_empty():
            scopes[model] = (index, scope)

    strategies = DEFAULT_STRATEGIES if strategies is None else strategies
    search_query = SearchQueryInput(query, embedding)
    base_documents = SearchDocument.objects.using(using).all()
    documents = authorized_documents(base_documents, scopes, filters)
    authorized = base_documents
    if scopes:
        try:
            # Strategies receive the lazy queryset. The tier queries reuse the compiled
            # policy SQL instead of rebuilding every model scope for each statement.
            authorized = base_documents.filter(compiled_filter(documents))
        except EmptyResultSet:
            scopes = {}
    by_label = {model._meta.label_lower: (model, index) for model, (index, _) in scopes.items()}
    priorities = {model: index.priority for model, (index, _) in scopes.items()}
    priority = Case(
        *[
            When(content_type=label, then=Value(index.priority))
            for label, (_, index) in by_label.items()
        ],
        default=Value(0),
        output_field=IntegerField(),
    )
    db_tiers, provider_tiers = defaultdict(list), defaultdict(list)
    if scopes:
        for strategy in strategies:
            db_tiers[strategy.tier].append(strategy)
    if include_providers or (include_providers is None and models is None):
        for provider in registry.providers.values():
            if not provider.deferred:
                provider_tiers[provider.tier].append(provider)
    if not db_tiers and not provider_tiers:
        return []

    results = []
    selected_before = None
    budget = _Budget(connection, options, nested=connection.in_atomic_block)
    atomic = transaction.atomic(using=using) if db_tiers else nullcontext()
    try:
        with atomic:
            for tier in sorted(db_tiers.keys() | provider_tiers.keys()):
                remaining = limit - len(results)
                if remaining <= 0 or monotonic() >= budget.end:
                    break
                if selected_before is not None and db_tiers[tier]:
                    # Exclude earlier results only when another database tier runs.
                    documents = documents.exclude(selected_before)
                    authorized = authorized.exclude(selected_before)
                    base_documents = base_documents.exclude(selected_before)
                    selected_before = None
                candidates = {}
                for strategy in db_tiers[tier]:
                    match = strategy.match(search_query, documents, limit=remaining)
                    if match is None:
                        continue
                    rows = []
                    if type(strategy) is IdentifierMatch and strategy.prefix and len(query) <= 3:
                        if not budget.arm():
                            break
                        keywords = strategy._prefix_keywords(search_query, using)
                        # Probe only enough keyword rows to tell a broad prefix from a miss
                        # or a selective lookup. Authorization stays in the document queries.
                        sample = list(
                            keywords.order_by().values_list("boost", flat=True)[:remaining]
                        )
                        if not sample:
                            continue
                        if len(sample) == remaining and MAX_FIELD_BOOST in sample and budget.arm():
                            rows = list(
                                _highest_prefix_rows(
                                    strategy._highest_boost_match(keywords),
                                    base_documents,
                                    scopes,
                                    filters,
                                    remaining,
                                )
                            )
                    if len(rows) < remaining and budget.arm():
                        rows = _matching_rows(match, authorized, priority, remaining)
                    hits = _results(rows, strategy, by_label)
                    for result in hits:
                        key = (result.model, result.object_id)
                        if key not in candidates or result.score > candidates[key].score:
                            candidates[key] = result
                for provider in provider_tiers[tier]:
                    if monotonic() >= budget.end:
                        break
                    for result in _provider_results(provider, query, context, remaining):
                        candidates[(provider.key, result.object_id)] = result
                ranked = sorted(
                    candidates.values(), key=lambda result: _sort_key(result, priorities)
                )
                selected = ranked[:remaining]
                results.extend(selected)
                selected_by_model = defaultdict(list)
                for result in selected:
                    if result.model:
                        selected_by_model[result.model._meta.label_lower].append(result.object_id)
                exclude = Q(pk__in=[])
                for label, ids in selected_by_model.items():
                    exclude |= Q(content_type=label, object_id__in=ids)
                if selected_by_model:
                    selected_before = (
                        exclude if selected_before is None else selected_before | exclude
                    )
            if hydrate and results:
                results = _hydrate(results, scopes, filters, using, budget)
            budget.set(budget.previous)
    except OperationalError as error:
        if getattr(error.__cause__, "sqlstate", None) != "57014":
            raise
    return results


def execute_deferred(registry, query, context, limit):
    query, _ = _inputs(query, limit, None)
    if not query:
        return []
    hits = [
        hit
        for provider in registry.providers.values()
        if provider.deferred
        for hit in _provider_results(provider, query, context, limit)
    ]
    return sorted(hits, key=lambda hit: _sort_key(hit, {}))[:limit]
