"""Progressive, authorization-aware search.

`SearchPlan.steps()` holds the search logic and performs no I/O. It yields operations
(`Configure`, `Statement`, `ProviderCall`) and receives their results, so the same plan
runs on Django's synchronous connection here and on an asyncio connection in `aio`.
"""

from collections import defaultdict
from contextlib import nullcontext
from dataclasses import dataclass, replace
from itertools import islice
from math import isfinite
from time import monotonic
from typing import Any

from django.conf import settings
from django.core.exceptions import EmptyResultSet
from django.db import OperationalError, connections, transaction
from django.db.models import Case, IntegerField, Q, Subquery, Value, When

from .authorization import authorized_documents, checked_queryset, compiled_filter
from .fields import MAX_FIELD_BOOST, KeywordField
from .models import SearchDocument
from .statements import Statement, instances_statement, values_statement
from .strategies import DEFAULT_STRATEGIES, IdentifierMatch
from .types import SearchContext, SearchOptions, SearchQueryInput, SearchResult


@dataclass(frozen=True, slots=True)
class Configure:
    """Set transaction-local settings. With preserve, reply with their previous values."""

    settings: dict[str, str]
    preserve: bool = False
    cap_timeout: bool = False


@dataclass(frozen=True, slots=True)
class ProviderCall:
    """Reply with up to `limit` hits from the provider."""

    provider: Any
    query: str
    context: SearchContext
    limit: int


_CURRENT_TIMEOUT_MS = (
    "(extract(epoch FROM current_setting('statement_timeout')::interval) * 1000)::int"
)


def configure_sql(operation):
    """Return the optional preserve query and the set_config query for an operation."""
    names = list(operation.settings)
    preserve = None
    if operation.preserve:
        preserve = (f"SELECT {', '.join('current_setting(%s)' for _ in names)}", names)
    timeout_cap = f"least(%s::int, nullif({_CURRENT_TIMEOUT_MS}, 0))::text"
    expressions = ", ".join(
        "set_config(%s, "
        + (timeout_cap if operation.cap_timeout and name == "statement_timeout" else "%s")
        + ", true)"
        for name in names
    )
    params = [part for pair in operation.settings.items() for part in pair]
    return preserve, (f"SELECT {expressions}", params)


class Messages:
    """Prepend the transaction-local settings to every statement in one simple-query message.

    PostgreSQL runs a multi-statement message as one implicit transaction, so the settings
    apply to the statement that follows and expire with it. This replaces BEGIN, a separate
    set_config round trip and COMMIT. It needs client-side parameter binding.
    """

    def __init__(self):
        self.settings: dict[str, str] = {}

    def configure(self, operation):
        self.settings.update(operation.settings)

    def sql(self, statement):
        if not self.settings:
            return statement.sql, statement.params
        _, (prefix, params) = configure_sql(Configure(self.settings, cap_timeout=True))
        return f"{prefix}; {statement.sql}", (*params, *statement.params)


def client_side_binding(settings_dict):
    return settings_dict["OPTIONS"].get("server_side_binding") is not True


class _Budget:
    def __init__(self, options):
        self.options = options
        self.end = monotonic() + options.timeout_ms / 1000
        # A statement can outlast the budget by the time since the timeout was last armed.
        # Re-arming costs a round trip, so keep the armed timeout within this tolerance.
        self.slack = min(options.timeout_ms / 10, 10) / 1000
        self.armed_at = 0.0
        self.previous: dict[str, str] = {}
        self.started = False

    def arm(self):
        """Return None when the budget is spent, otherwise the settings that must change."""
        now = monotonic()
        remaining = int((self.end - now) * 1000)
        if remaining <= 0:
            return None
        if self.started and now - self.armed_at <= self.slack:
            return {}
        self.armed_at = now
        changes = {"statement_timeout": str(remaining)}
        if not self.started:
            if self.options.work_mem_kb is not None:
                changes["work_mem"] = f"{self.options.work_mem_kb}kB"
            if self.options.jit is not None:
                changes["jit"] = "on" if self.options.jit else "off"
        return changes


def _provider_results(provider, hits, limit):
    seen = set()
    for hit in islice(hits, limit):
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
        return None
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
            url=index.url_for(row["object_id"]),
        )
        hits.append(result)
    return hits


def prepare(registry, query, limit, options, using, models):
    """Validate input and return (query, options, alias, unscoped sources), or None."""
    query, options = _inputs(query, limit, options)
    if not query:
        return None
    using = using or getattr(settings, "PGSNOOP_SEARCH_ALIAS", "default")
    if connections[using].vendor != "postgresql":
        raise RuntimeError("pgsnoop requires PostgreSQL.")
    model_list = registry.indexes if models is None else dict.fromkeys(models)
    sources = {model: model._base_manager.using(using).all() for model in model_list}
    return query, options, using, sources


class SearchPlan:
    def __init__(
        self,
        registry,
        query,
        context,
        *,
        options,
        using,
        policies,
        models,
        filters,
        limit,
        strategies,
        include_providers,
        hydrate,
        embedding,
        nested,
    ):
        self.query, self.context, self.using, self.limit = query, context, using, limit
        self.hydrate, self.nested = hydrate, nested
        self.filters = filters = filters or {}
        self.results: list[SearchResult] = []
        scopes = {}
        for model, policy in policies.items():
            scope = checked_queryset(policy, model, using)
            if model in filters:
                checked_queryset(filters[model], model, using)
            if not scope.query.is_empty():
                scopes[model] = (registry.indexes[model], scope)

        self.search_query = SearchQueryInput(query, embedding)
        self.base_documents = SearchDocument.objects.using(using).all()
        self.documents = authorized_documents(self.base_documents, scopes, filters)
        self.authorized = self.base_documents
        if scopes:
            try:
                # Strategies receive the lazy queryset. The tier queries reuse the compiled
                # policy SQL instead of rebuilding every model scope for each statement.
                self.authorized = self.base_documents.filter(compiled_filter(self.documents))
            except EmptyResultSet:
                scopes = {}
        self.scopes = scopes
        self.by_label = {
            model._meta.label_lower: (model, index) for model, (index, _) in scopes.items()
        }
        self.priorities = {model: index.priority for model, (index, _) in scopes.items()}
        self.priority = Case(
            *[
                When(content_type=label, then=Value(index.priority))
                for label, (_, index) in self.by_label.items()
            ],
            default=Value(0),
            output_field=IntegerField(),
        )
        self.db_tiers, self.provider_tiers = defaultdict(list), defaultdict(list)
        if scopes:
            for strategy in DEFAULT_STRATEGIES if strategies is None else strategies:
                self.db_tiers[strategy.tier].append(strategy)
        if include_providers or (include_providers is None and models is None):
            for provider in registry.providers.values():
                if not provider.deferred:
                    self.provider_tiers[provider.tier].append(provider)
        self.budget = _Budget(options)

    @property
    def empty(self):
        return not self.db_tiers and not self.provider_tiers

    @property
    def uses_database(self):
        return bool(self.db_tiers)

    def _arm(self):
        first = not self.budget.started
        changes = self.budget.arm()
        if changes is None:
            return False
        self.budget.started = True
        if changes:
            preserve = self.nested and first
            previous = yield Configure(changes, preserve=preserve, cap_timeout=True)
            if preserve:
                self.budget.previous.update(previous)
        return True

    @staticmethod
    def _fetch(statement: Statement | None):
        if statement is None:
            return []
        return (yield statement)

    def steps(self):
        query, budget = self.query, self.budget
        selected_before = None
        for tier in sorted(self.db_tiers.keys() | self.provider_tiers.keys()):
            remaining = self.limit - len(self.results)
            if remaining <= 0 or monotonic() >= budget.end:
                break
            if selected_before is not None and self.db_tiers[tier]:
                # Exclude earlier results only when another database tier runs.
                self.documents = self.documents.exclude(selected_before)
                self.authorized = self.authorized.exclude(selected_before)
                self.base_documents = self.base_documents.exclude(selected_before)
                selected_before = None
            candidates = {}
            for strategy in self.db_tiers[tier]:
                match = strategy.match(self.search_query, self.documents, limit=remaining)
                if match is None:
                    continue
                rows = []
                if type(strategy) is IdentifierMatch and strategy.prefix and len(query) <= 3:
                    if not (yield from self._arm()):
                        break
                    keywords = strategy._prefix_keywords(self.search_query, self.using)
                    # Probe only enough keyword rows to tell a broad prefix from a miss
                    # or a selective lookup. Authorization stays in the document queries.
                    sample = yield from self._fetch(
                        values_statement(keywords.order_by().values("boost")[:remaining])
                    )
                    sample = [row["boost"] for row in sample]
                    if not sample:
                        continue
                    if (
                        len(sample) == remaining
                        and MAX_FIELD_BOOST in sample
                        and (yield from self._arm())
                    ):
                        highest = _highest_prefix_rows(
                            strategy._highest_boost_match(keywords),
                            self.base_documents,
                            self.scopes,
                            self.filters,
                            remaining,
                        )
                        if highest is not None:
                            rows = yield from self._fetch(values_statement(highest))
                if len(rows) < remaining and (yield from self._arm()):
                    rows = yield from self._fetch(
                        values_statement(
                            _matching_rows(match, self.authorized, self.priority, remaining)
                        )
                    )
                for result in _results(rows, strategy, self.by_label):
                    key = (result.model, result.object_id)
                    if key not in candidates or result.score > candidates[key].score:
                        candidates[key] = result
            for provider in self.provider_tiers[tier]:
                if monotonic() >= budget.end:
                    break
                hits = yield ProviderCall(provider, query, self.context, remaining)
                for result in _provider_results(provider, hits, remaining):
                    candidates[(provider.key, result.object_id)] = result
            ranked = sorted(
                candidates.values(), key=lambda result: _sort_key(result, self.priorities)
            )
            selected = ranked[:remaining]
            self.results.extend(selected)
            selected_by_model = defaultdict(list)
            for result in selected:
                if result.model:
                    selected_by_model[result.model._meta.label_lower].append(result.object_id)
            exclude = Q(pk__in=[])
            for label, ids in selected_by_model.items():
                exclude |= Q(content_type=label, object_id__in=ids)
            if selected_by_model:
                selected_before = exclude if selected_before is None else selected_before | exclude
        if self.hydrate and self.results:
            yield from self._hydrate()
        if budget.previous:
            yield Configure(budget.previous)

    def _hydrate(self):
        grouped = defaultdict(list)
        for result in self.results:
            if result.model:
                grouped[result.model].append(result.object_id)
        instances = {}
        for model, ids in grouped.items():
            if not (yield from self._arm()):
                return
            _, scope = self.scopes[model]
            source = (
                model._base_manager.using(self.using)
                .filter(pk__in=ids)
                .filter(pk__in=Subquery(scope.values("pk")))
            )
            if model in self.filters:
                source = source.filter(pk__in=Subquery(self.filters[model].values("pk")))
            found = yield from self._fetch(instances_statement(source))
            instances[model] = {str(instance.pk): instance for instance in found}
        self.results = [
            replace(result, instance=instances[result.model][result.object_id])
            if result.model
            else result
            for result in self.results
            if not result.model or result.object_id in instances[result.model]
        ]


def _perform(operation, connection, messages):
    if isinstance(operation, Statement):
        sql, params = messages.sql(operation) if messages else (operation.sql, operation.params)
        with connection.cursor() as cursor:
            cursor.execute(sql, params)
            while cursor.nextset():
                pass
            return operation.decode(cursor.fetchall())
    if isinstance(operation, Configure):
        if messages:
            messages.configure(operation)
            return {}
        preserve, assign = configure_sql(operation)
        previous = {}
        with connection.cursor() as cursor:
            if preserve:
                cursor.execute(*preserve)
                previous = dict(zip(operation.settings, cursor.fetchone(), strict=True))
            cursor.execute(*assign)
        return previous
    if isinstance(operation, ProviderCall):
        return operation.provider.search(operation.query, operation.context, limit=operation.limit)
    raise TypeError(f"Unknown search operation {operation!r}.")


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
    prepared = prepare(registry, query, limit, options, using, models)
    if prepared is None:
        return []
    query, options, using, sources = prepared
    connection = connections[using]
    policies = {
        model: registry.indexes[model].scope_queryset(source, context)
        for model, source in sources.items()
    }
    plan = SearchPlan(
        registry,
        query,
        context,
        options=options,
        using=using,
        policies=policies,
        models=models,
        filters=filters,
        limit=limit,
        strategies=strategies,
        include_providers=include_providers,
        hydrate=hydrate,
        embedding=embedding,
        nested=connection.in_atomic_block,
    )
    if plan.empty:
        return []
    return run_plan(plan)


def run_plan(plan):
    """Run a plan on Django's connection for the plan's alias and return its results."""
    using = plan.using
    connection = connections[using]
    plan.nested = connection.in_atomic_block
    # Outside the caller's transaction, each statement carries its settings in one message.
    combined = (
        plan.uses_database
        and not connection.in_atomic_block
        and connection.get_autocommit()
        and client_side_binding(connection.settings_dict)
    )
    messages = Messages() if combined else None
    atomic = (
        transaction.atomic(using=using) if plan.uses_database and not combined else nullcontext()
    )
    try:
        with atomic:
            steps = plan.steps()
            reply = None
            try:
                while True:
                    reply = _perform(steps.send(reply), connection, messages)
            except StopIteration:
                pass
    except OperationalError as error:
        if getattr(error.__cause__, "sqlstate", None) != "57014":
            raise
    return plan.results


def deferred_providers(registry):
    return [provider for provider in registry.providers.values() if provider.deferred]


def rank_deferred(hits, limit):
    return sorted(hits, key=lambda hit: _sort_key(hit, {}))[:limit]


def execute_deferred(registry, query, context, limit):
    query, _ = _inputs(query, limit, None)
    if not query:
        return []
    hits = [
        hit
        for provider in deferred_providers(registry)
        for hit in _provider_results(provider, provider.search(query, context, limit=limit), limit)
    ]
    return rank_deferred(hits, limit)
