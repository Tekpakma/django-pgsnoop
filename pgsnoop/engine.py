"""Progressive, authorization-aware search.

`SearchPlan.steps()` holds the search logic and performs no I/O. It yields operations
(`Configure`, `Statement`, `ProviderCall`) and receives their results, so the same plan
runs on Django's synchronous connection here and on an asyncio connection in `aio`.
"""

import logging
from collections import Counter, defaultdict
from contextlib import nullcontext
from dataclasses import dataclass, replace
from functools import cached_property
from itertools import islice
from math import isfinite
from time import monotonic
from typing import Any

from django.conf import settings
from django.core.exceptions import EmptyResultSet
from django.db import OperationalError, connections, transaction
from django.db.models import BooleanField, Case, Expression, IntegerField, Subquery, Value, When
from psycopg.errors import QueryCanceled

from . import scope_first as scope_first_module
from . import statement_cache
from .authorization import (
    CompiledFilter,
    authorized_documents,
    checked_queryset,
    compiled_filter,
    query_cancelled,
    queryset_keys,
    resolve_access,
    resolve_scopes,
    verification_statement,
    without_hidden,
)
from .fields import MAX_FIELD_BOOST, KeywordField
from .models import SearchDocument
from .observability import current_stats
from .scope_first import keyed_documents, scope_keys, scoped_statement
from .statement_cache import Slot, SlotText, Uncacheable
from .statements import RESULT_ORDER, Statement, instances_statement, values_statement
from .strategies import (
    DEFAULT_STRATEGIES,
    FullTextMatch,
    FullTextPrefixMatch,
    FuzzyMatch,
    IdentifierMatch,
    TitleMatch,
)
from .types import (
    SearchContext,
    SearchOptions,
    SearchQueryInput,
    SearchResponse,
    SearchResult,
    Tier,
)

logger = logging.getLogger("pgsnoop")

# Scopes recently seen with more visible rows than the scope-first probe accepts. Skipping
# the probe for them saves its planning and fallback work; both paths apply the same
# authorization, so a stale entry only costs speed, never correctness.
_LARGE_SCOPE_SECONDS = 60.0
_LARGE_SCOPE_ENTRIES = 4096
_large_scopes: dict = {}

# Indexes with access keys fetch this many extra rows per tier, so that a result the live
# policy denies at verification does not normally shorten the page.
_VERIFY_MARGIN = 5
# Verification runs even after the budget is spent, then capped at this timeout: without
# it, the results already found could not be returned.
_VERIFY_GRACE_MS = 20


def _known_large_scope(key):
    if key is None:
        return False
    expires = _large_scopes.get(key)
    if expires is None:
        return False
    if expires < monotonic():
        _large_scopes.pop(key, None)
        return False
    return True


def _remember_large_scope(key):
    if key is None:
        return
    if len(_large_scopes) >= _LARGE_SCOPE_ENTRIES:
        _large_scopes.clear()
    _large_scopes[key] = monotonic() + _LARGE_SCOPE_SECONDS


@dataclass(frozen=True, slots=True)
class Configure:
    """Set transaction-local settings. With preserve, reply with their previous values."""

    settings: dict[str, str]
    preserve: bool = False
    cap_timeout: bool = False


@dataclass(frozen=True, slots=True)
class ProviderCall:
    """Reply with up to `limit` hits from the provider, or None when it failed or ran out of time."""

    provider: Any
    query: str
    context: SearchContext
    limit: int
    # time.monotonic() value after which the hits no longer count; None for no limit.
    deadline: float | None = None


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
        settings = self.settings
        if statement.optional_timeout_ms is not None:
            settings = {**settings, "statement_timeout": str(statement.optional_timeout_ms)}
        if not settings:
            return statement.sql, statement.params
        _, (prefix, params) = configure_sql(Configure(settings, cap_timeout=True))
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

    def fuzzy_timeout(self):
        timeout = self.options.fuzzy_supplement_timeout_ms
        if timeout is not None and monotonic() + timeout / 1000 < self.end:
            return timeout
        return None


def _valid_score(score):
    return isinstance(score, (int, float)) and not isinstance(score, bool) and isfinite(score)


def _provider_results(provider, hits, limit):
    seen = set()
    for hit in islice(hits, limit):
        if hit.key in seen or not _valid_score(hit.score):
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
    if not isinstance(query, str):
        raise TypeError("The search text must be a string.")
    if len(query) > options.max_query_length or "\x00" in query or not _encodable(query):
        raise ValueError("Invalid search text length or content.")
    return query.strip(), options


def _encodable(text):
    # Lone surrogates, e.g. from broken JSON escapes, cannot be sent to PostgreSQL.
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _matching_rows(match, documents, priority, limit):
    return (
        documents.filter(match.predicate)
        .annotate(_score=match.score, _priority=priority)
        .order_by(*RESULT_ORDER)
        .values(
            "content_type", "object_id", "title", "description", "metadata", "_score", "_priority"
        )
    )[:limit]


def _constant_score_rows(match, documents, branches, limit):
    # The score and model priority are constant within each branch. PostgreSQL can
    # walk the object ID index in the final tie order and stop after enough visible hits.
    rows = [
        _matching_rows(match, documents.filter(predicate), Value(priority), limit)
        for priority, predicate in branches
    ]
    if not rows:
        return None
    first, *rest = rows
    return first.union(*rest, all=True).order_by(*RESULT_ORDER)[:limit] if rest else first


def _strongest(scopes):
    # Only current schema versions are eligible, so a model must declare this boost.
    return [
        model
        for model, (index, _) in scopes.items()
        if any(
            isinstance(field, KeywordField) and field.boost == MAX_FIELD_BOOST
            for field in index.fields().values()
        )
    ]


def _word_prefix_probe(match, documents, groups, limit):
    branches = []
    window = min(2048, 128 * limit, 8192 // len(groups))
    for label, priority in groups:
        head = (
            SearchDocument.objects.using(documents.db)
            .filter(content_type=label)
            .order_by("object_id")
            .values("pk")[:window]
        )
        bounded = documents.filter(content_type=label, pk__in=Subquery(head))
        branches.append(_matching_rows(match, bounded, Value(priority), limit))
    first, *rest = branches
    return first.union(*rest, all=True) if rest else first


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
    unknown = [model for model in model_list if model not in registry.indexes]
    if unknown:
        labels = ", ".join(getattr(model, "__name__", repr(model)) for model in unknown)
        raise ValueError(f"Not registered for search: {labels}.")
    sources = {model: registry.indexes[model].source_queryset(model, using) for model in model_list}
    return query, options, using, sources


# Strategies whose SQL depends only on their configuration and on whether match() applies;
# the search text reaches it only unchanged. Subclasses are not included.
_BUILT_IN = frozenset({IdentifierMatch, TitleMatch, FullTextMatch, FullTextPrefixMatch, FuzzyMatch})


class _NotReusable(Expression):
    """Stands in for the document queryset passed to a strategy's match() while compiling a
    statement for the cache: the authorization it would embed is request-specific."""

    conditional = True
    output_field = BooleanField()

    def as_sql(self, compiler, connection):
        raise Uncacheable


class _NotExcluded(Expression):
    """Exclude (content_type, object_id) pairs returned by earlier tiers using two text[]
    parameters, so the SQL does not depend on how many rows or models earlier tiers matched."""

    conditional = True
    output_field = BooleanField()

    def __init__(self, labels, object_ids):
        super().__init__()
        self.labels = labels
        self.object_ids = object_ids

    def as_sql(self, compiler, connection):
        table = compiler.quote_name_unless_alias(compiler.query.base_table)
        return (
            "NOT EXISTS (SELECT FROM unnest(%s::text[], %s::text[]) "
            "AS pgsnoop_excluded(content_type, object_id) "
            f'WHERE pgsnoop_excluded.content_type = {table}."content_type" '
            f'AND pgsnoop_excluded.object_id = {table}."object_id")',
            [self.labels, self.object_ids],
        )


def _marked(compiled, prefix):
    return CompiledFilter(
        compiled.sql, [Slot((prefix, k)) for k in range(len(compiled.params))], compiled.alias
    )


def _slots(prefix, params):
    return {(prefix, k): param for k, param in enumerate(params)}


# Ends the key of a strategy outside pgsnoop, whose statements are checked more strictly.
_CUSTOM = object()


def _matcher(match, rebuild):
    """The match for a view: `match` with the request's values, or `rebuild(view)` with
    markers, which must apply exactly when the plain match does."""

    def matcher(view):
        if not view.marked:
            return match
        marked = rebuild(view)
        if marked is None:
            raise Uncacheable
        return marked

    return matcher


class _View:
    """The querysets one search state builds its statements from, either with the request's
    values or, for the statement cache, with markers in their place."""

    def __init__(self, plan, marked):
        self.plan, self.marked = plan, marked
        self.query = plan.search_query
        if marked:
            self.query = SearchQueryInput(SlotText(plan.query, "text"), self.query.embedding)

    @cached_property
    def documents(self):
        plan = self.plan
        if self.marked:
            return plan._base.filter(_NotReusable())
        return plan._excluded(plan._documents, False)

    @cached_property
    def base(self):
        return self.plan._excluded(self.plan._base, self.marked)

    @cached_property
    def authorized(self):
        plan = self.plan
        authorization = _marked(plan._authorization, "a") if self.marked else plan._authorization
        return plan._excluded(plan._base.filter(authorization), self.marked)

    def branch(self, model):
        branch = self.plan._branch(model)
        if branch is None or not self.marked:
            return branch
        return _marked(branch, ("b", model._meta.label_lower))

    @property
    def scope_keys(self):
        sql, params = self.plan._scope_keys
        if self.marked:
            params = tuple(Slot(("s", k)) for k in range(len(params)))
        return sql, params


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
        access=None,
    ):
        self.query, self.context, self.using, self.limit = query, context, using, limit
        self.hydrate, self.nested = hydrate, nested
        self.filters = filters = filters or {}
        self.results: list[SearchResult] = []
        self.complete = True
        scopes = {}
        for model, policy in policies.items():
            scope = checked_queryset(policy, model, using)
            if model in filters:
                checked_queryset(filters[model], model, using)
            if not scope.query.is_empty():
                scopes[model] = (registry.indexes[model], scope)
        access = access or {}
        # Models whose documents are found by their stored access keys. Their results are
        # confirmed against the live policy before the response can include them.
        self.access = {model: access[model] for model in scopes if model in access}
        self._margin = _VERIFY_MARGIN if self.access else 0
        self._spares: list[SearchResult] = []
        self._verified = False

        self.search_query = SearchQueryInput(query, embedding)
        self._base = SearchDocument.objects.using(using).all()
        self._documents = authorized_documents(self._base, scopes, filters, self.access)
        self._authorization = None
        if scopes:
            try:
                # Strategies receive the lazy queryset. The tier queries reuse the compiled
                # policy SQL instead of rebuilding every model scope for each statement.
                self._authorization = compiled_filter(self._documents)
            except EmptyResultSet:
                scopes = {}
        self.scopes = scopes
        # Results of earlier tiers that later database tiers exclude, see _exclude().
        self._excluded_labels: list[str] = []
        self._excluded_ids: list[str] = []
        self._views: dict[bool, _View] = {}
        self._branches: dict = {}
        # Request values by the slot their markers compile to, see statement_cache.
        self._values: dict = {"text": query}
        self._strings = {query}
        self._cache_size, self._cache_verify = 0, False
        if self._authorization is not None:
            self._cache_size, self._cache_verify = statement_cache.configuration()
            self._values.update(_slots("a", self._authorization.params))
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
        self._scope_overflow = False
        self.stats = current_stats()

    @property
    def empty(self):
        return not self.db_tiers and not self.provider_tiers

    @property
    def uses_database(self):
        return bool(self.db_tiers)

    def response(self):
        results = self.results
        if self.access and not self._verified:
            # Only results confirmed by the live policy leave the plan, also when a
            # cancellation or error ended it before verification.
            results = [result for result in results if result.model not in self.access]
        return SearchResponse(results, complete=self.complete)

    def _has_time(self):
        if monotonic() >= self.budget.end:
            self.complete = False
            return False
        return True

    def _arm(self):
        first = not self.budget.started
        changes = self.budget.arm()
        if changes is None:
            self.complete = False
            return False
        self.budget.started = True
        if changes:
            preserve = self.nested and first
            previous = yield Configure(changes, preserve=preserve, cap_timeout=True)
            if preserve:
                self.budget.previous.update(previous)
        return True

    def _fetch(self, statement: Statement | None, *, optional_timeout_ms: int | None = None):
        if statement is None:
            return []
        if optional_timeout_ms is not None:
            statement = replace(statement, optional_timeout_ms=optional_timeout_ms)
        self.stats.statements += 1
        rows = yield statement
        if rows is None:
            self.complete = False
            return []
        return rows

    @cached_property
    def _scope_keys(self):
        # Indexes with access keys use the key index instead of reading their policies.
        keys = None if self.access else scope_keys(self.scopes)
        if keys is not None:
            self._values.update(_slots("s", keys[1]))
        return keys

    @cached_property
    def _scope_cache_key(self):
        keys = self._scope_keys
        if keys is None:
            return None
        key = (self.using, *keys)
        try:
            hash(key)
        except TypeError:
            return None
        return key

    def _branch(self, model):
        """The authorization of one model as a compiled filter, or None if it is empty."""
        if model not in self._branches:
            try:
                branch = compiled_filter(
                    authorized_documents(
                        self._base, {model: self.scopes[model]}, self.filters, self.access
                    )
                )
            except EmptyResultSet:
                branch = None
            else:
                self._values.update(_slots(("b", model._meta.label_lower), branch.params))
            self._branches[model] = branch
        return self._branches[model]

    def _view(self, marked):
        view = self._views.get(marked)
        if view is None:
            view = self._views[marked] = _View(self, marked)
        return view

    def _exclude(self, groups):
        """Exclude the results of earlier tiers from later database tiers.

        Each group holds the (label, object IDs) pairs one tier selected; the groups of tiers
        without a database strategy are combined and applied before the next one that has
        one.
        """
        for group in groups:
            for label, ids in group:
                for object_id in ids:
                    self._excluded_labels.append(label)
                    self._excluded_ids.append(object_id)
        self._values["excluded_labels"] = list(self._excluded_labels)
        self._values["excluded_ids"] = list(self._excluded_ids)
        self._views.clear()

    def _excluded(self, queryset, marked):
        if not self._excluded_labels:
            return queryset
        if marked:
            return queryset.filter(_NotExcluded(Slot("excluded_labels"), Slot("excluded_ids")))
        return queryset.filter(_NotExcluded(list(self._excluded_labels), list(self._excluded_ids)))

    @property
    def _exclusion_shape(self):
        return bool(self._excluded_labels)

    @cached_property
    def _shape(self):
        """What decides the SQL of every statement of this search, apart from the
        statement's own site key: the database, the compiled authorization and the model
        priorities. The authorization covers the models, their policies, access keys, filters,
        schema versions and outbox state; its parameters are bound per request."""
        settings_dict = connections[self.using].settings_dict
        authorization = self._authorization
        assert authorization is not None  # Statements are only built for authorized scopes.
        return (
            self.using,
            settings_dict["ENGINE"],
            client_side_binding(settings_dict),
            authorization.sql,
            len(authorization.params),
            tuple((label, index.priority) for label, (_, index) in self.by_label.items()),
        )

    def _strategy_key(self, strategy, *methods):
        """What decides the SQL of the strategy's matches, or None if they are not cached.

        Built-in strategies are frozen dataclasses: their configuration and the methods the
        statement calls determine the SQL. Other strategies opt in with
        `statement_cache_key(query)`.
        """
        kind = type(strategy)
        implementations = tuple(getattr(kind, method, None) for method in methods)
        if kind in _BUILT_IN:
            return (strategy, implementations)
        shape = getattr(strategy, "statement_cache_key", None)
        if shape is None:
            return None
        key = shape(self.search_query)
        return None if key is None else (kind, key, implementations, _CUSTOM)

    def _statement(self, site, build):
        """The statement `build(view)` compiles, taken from the statement cache when `site`
        is a key for its SQL apart from the search state in `_shape`."""
        size = self._cache_size
        if site is None or not size:
            return build(self._view(False))
        key = (self._shape, self._exclusion_shape, site)
        try:
            entry = statement_cache.cache.get(key)
        except TypeError:  # An unhashable strategy configuration.
            return build(self._view(False))
        if entry is None:
            try:
                entry = statement_cache.template(
                    build(self._view(True)),
                    self._strings,
                    text=self.query if site[1][-1] is _CUSTOM else None,
                )
            except statement_cache.Copied:
                return build(self._view(False))
            except Uncacheable:
                entry = statement_cache.UNCACHEABLE
            statement_cache.cache.put(key, entry, size)
            if entry is not statement_cache.UNCACHEABLE:
                self.stats.statement_cache_misses += 1
        elif entry is not statement_cache.UNCACHEABLE:
            self.stats.statement_cache_hits += 1
        if entry is statement_cache.UNCACHEABLE:
            return build(self._view(False))
        statement = entry.bind(self._values)
        if self._cache_verify:
            statement_cache.verify(statement, build(self._view(False)))
        return statement

    def _ranked_matches(self, matcher, key, limit, *, scope_first=False, optional_timeout_ms=None):
        large = (
            scope_first and not self._scope_overflow and _known_large_scope(self._scope_cache_key)
        )
        keys = self._scope_keys if scope_first and not (self._scope_overflow or large) else None

        def build(view):
            match = matcher(view)
            statement = values_statement(
                _matching_rows(match, view.authorized, self.priority, limit)
            )
            if statement is None or keys is None:
                return statement
            by_key = values_statement(
                _matching_rows(match, keyed_documents(view.authorized), self.priority, 1)
            )
            if by_key is None:
                return statement
            return scoped_statement(statement, by_key, view.scope_keys, limit) or statement

        scope = keys and (keys[0], len(keys[1]), scope_first_module._SCOPE_LIMIT)
        statement = self._statement(key and ("rows", key, limit, scope), build)
        if statement is None:
            return []
        if large:
            self._scope_overflow = True
        if not (yield from self._arm()):
            return []
        rows = yield from self._fetch(statement, optional_timeout_ms=optional_timeout_ms)
        if statement.scoped and rows:
            self._scope_overflow, *rows = rows
            if self._scope_overflow:
                _remember_large_scope(self._scope_cache_key)
        return rows

    def _short_word_prefix(self, matcher, key, limit):
        if not (yield from self._arm()):
            return []
        groups = sorted(
            ((label, index.priority) for label, (_, index) in self.by_label.items()),
            key=lambda group: (-group[1], group[0]),
        )
        probe = self._statement(
            key and ("probe", key, limit),
            lambda view: values_statement(
                _word_prefix_probe(matcher(view), view.authorized, groups, limit)
            ),
        )
        rows = yield from self._fetch(probe)
        counts = Counter(row["content_type"] for row in rows)
        ahead: list[str] = []
        for label, _ in groups:
            if counts[label] >= limit:
                # This model fills the page from its first IDs. Only earlier models
                # can improve the page, so avoid ranking the rest of this model.
                selected = [row for row in rows if row["content_type"] == label]
                if ahead and (yield from self._arm()):
                    earlier = tuple(ahead)
                    indexed = self._statement(
                        key and ("ahead", key, limit, earlier),
                        lambda view: values_statement(
                            _matching_rows(
                                matcher(view),
                                view.authorized.filter(content_type__in=earlier),
                                self.priority,
                                limit,
                            )
                        ),
                    )
                    selected.extend((yield from self._fetch(indexed)))
                return selected
            ahead.append(label)
        if not (yield from self._arm()):
            return []
        indexed = self._statement(
            key and ("rows", key, limit, None),
            lambda view: values_statement(
                _matching_rows(matcher(view), view.authorized, self.priority, limit)
            ),
        )
        return (yield from self._fetch(indexed))

    def _short_identifier_prefix(self, strategy, remaining, fetch):
        """Rows of a short identifier prefix that settle the tier at the highest boost."""
        key = self._strategy_key(strategy, "_prefix_keywords")
        # Probe only enough keyword rows to tell a broad prefix from a miss or a selective
        # lookup. Authorization stays in the document queries.
        sample = self._statement(
            key and ("sample", key, remaining),
            lambda view: values_statement(
                strategy._prefix_keywords(view.query, self.using)
                .order_by()
                .values("boost")[:remaining]
            ),
        )
        boosts = [row["boost"] for row in (yield from self._fetch(sample))]
        if not boosts:
            return None
        if len(boosts) < remaining or MAX_FIELD_BOOST not in boosts or not (yield from self._arm()):
            return []
        strongest = [(model, self._branch(model)) for model in _strongest(self.scopes)]
        key = self._strategy_key(strategy, "_prefix_keywords", "_highest_boost_match")
        branches = tuple(
            (model._meta.label_lower, None if branch is None else (branch.sql, len(branch.params)))
            for model, branch in strongest
        )

        def build(view):
            match = strategy._highest_boost_match(strategy._prefix_keywords(view.query, self.using))
            predicates = [
                (self.scopes[model][0].priority, predicate)
                for model, _ in strongest
                if (predicate := view.branch(model)) is not None
            ]
            highest = _constant_score_rows(match, view.base, predicates, fetch)
            return None if highest is None else values_statement(highest)

        statement = self._statement(key and ("highest", key, fetch, branches), build)
        return (yield from self._fetch(statement))

    def steps(self):
        query, budget = self.query, self.budget
        words = query.rsplit(maxsplit=1)
        last_word = words[-1]
        can_probe_scope = len(self.scopes) > 1 and len(words) == 2 and len(last_word) > 4
        pending: list[tuple] = []
        tiers = sorted(self.db_tiers.keys() | self.provider_tiers.keys())
        for tier in tiers:
            remaining = self.limit - len(self.results)
            if remaining <= 0 or not self._has_time():
                break
            # Spare rows beyond the page replace results that verification drops.
            fetch = remaining + self._margin
            strategies = self.db_tiers[tier]
            providers = self.provider_tiers[tier]
            if pending and strategies:
                # Exclude earlier results only when another database tier runs.
                self._exclude(tuple(pending))
                pending = []
            tier_started = monotonic()
            candidates: dict[tuple[object, str], SearchResult] = {}
            for strategy in strategies:
                supplemental = False
                if type(strategy) is FuzzyMatch:
                    supplemental = any(hit.model is not None for hit in self.results)
                    if supplemental and (
                        strategy.fallback_only
                        or (
                            len(last_word) < strategy.min_length
                            and any(
                                hit.model is not None and hit.tier == Tier.FULL_TEXT_PREFIX
                                for hit in self.results
                            )
                        )
                    ):
                        continue
                if (
                    type(strategy) is FullTextPrefixMatch
                    and strategy.fallback_only
                    and any(hit.model is not None for hit in self.results)
                ):
                    continue
                match = strategy.match(self.search_query, self._view(False).documents, limit=fetch)
                if match is None:
                    continue
                key = self._strategy_key(strategy, "match")
                matcher = _matcher(
                    match,
                    lambda view, s=strategy, n=fetch: s.match(view.query, view.documents, limit=n),
                )
                rows = []
                if type(strategy) is IdentifierMatch and strategy.prefix and len(query) <= 3:
                    if not (yield from self._arm()):
                        break
                    rows = yield from self._short_identifier_prefix(strategy, remaining, fetch)
                    if rows is None:
                        continue
                if type(strategy) is FullTextPrefixMatch and len(last_word) <= 4:
                    rows = yield from self._short_word_prefix(matcher, key, fetch)
                elif len(rows) < remaining:
                    scope_first = (
                        can_probe_scope
                        and type(strategy) in (FullTextMatch, FullTextPrefixMatch, FuzzyMatch)
                        and not any(hit.model is not None for hit in self.results)
                    )
                    rows = yield from self._ranked_matches(
                        matcher,
                        key,
                        fetch,
                        scope_first=scope_first,
                        optional_timeout_ms=budget.fuzzy_timeout() if supplemental else None,
                    )
                    if type(strategy) is FuzzyMatch and not supplemental and not rows:
                        fallback = strategy._whole_word_match(self.search_query)
                        if fallback is not None:
                            rows = yield from self._ranked_matches(
                                _matcher(
                                    fallback,
                                    lambda view, s=strategy: s._whole_word_match(view.query),
                                ),
                                self._strategy_key(strategy, "_whole_word_match"),
                                fetch,
                            )
                for result in _results(rows, strategy, self.by_label):
                    key = (result.model, result.object_id)
                    if key not in candidates or result.score > candidates[key].score:
                        candidates[key] = result
            for provider in providers:
                if not self._has_time():
                    break
                hits = yield ProviderCall(provider, query, self.context, remaining, budget.end)
                if hits is None:
                    self.complete = False
                    self.stats.failed_providers.append(provider.key)
                    continue
                for result in _provider_results(provider, hits, remaining):
                    candidates[(provider.key, result.object_id)] = result
            ranked = sorted(
                candidates.values(), key=lambda result: _sort_key(result, self.priorities)
            )
            selected = ranked[:remaining]
            self.results.extend(selected)
            # Only a tier that fills the page leaves spares, and it is the last tier.
            self._spares = ranked[remaining:fetch]
            self.stats.tier_ms[int(tier)] = (monotonic() - tier_started) * 1000
            if (
                self.complete
                and remaining > 1
                and len(selected) == len(self.results) == 1
                and not providers
                and len(strategies) == 1
                and type(strategy := strategies[0]) is IdentifierMatch
                and strategy.stop_on_unique
            ):
                # The exact tier has already checked uniqueness within the authorized scope.
                break
            selected_by_model = defaultdict(list)
            for result in selected:
                if result.model:
                    selected_by_model[result.model._meta.label_lower].append(result.object_id)
            if selected_by_model:
                pending.append(
                    tuple((label, tuple(ids)) for label, ids in selected_by_model.items())
                )
        if self.access:
            yield from self._verify()
        if self.hydrate and self.results:
            yield from self._hydrate()
        if budget.previous:
            yield Configure(budget.previous)

    def _verify(self):
        """Keep only results of keyed indexes that the live policies allow.

        Stored keys can lag behind the source data, for example an object moved to another
        group before a worker re-rendered it, so they only preselect. One statement checks
        the page and its spares by primary key; denied results are dropped and spares fill
        their places. If that leaves a full page short, results the stale rows displaced
        may be missing, so the response is incomplete.
        """
        candidates = [*self.results, *self._spares]
        wanted = defaultdict(list)
        for result in candidates:
            if result.model in self.access:
                wanted[result.model].append(result.object_id)
        allowed = set()
        if wanted:
            statement = verification_statement(self.scopes, wanted, self.using)
            timeout = None if (yield from self._arm()) else _VERIFY_GRACE_MS
            rows = yield from self._fetch(statement, optional_timeout_ms=timeout)
            allowed = {(self.by_label[label][0], object_id) for label, object_id in rows}
        kept = [
            result
            for result in candidates
            if result.model not in self.access or (result.model, result.object_id) in allowed
        ]
        if len(self.results) == self.limit and len(kept) < self.limit:
            self.complete = False
        self.stats.denied += len(candidates) - len(kept)
        self.results, self._spares, self._verified = kept[: self.limit], [], True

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
                .filter(pk__in=queryset_keys(scope))
            )
            if model in self.filters:
                source = source.filter(pk__in=queryset_keys(self.filters[model]))
            found = yield from self._fetch(instances_statement(source))
            instances[model] = {str(instance.pk): instance for instance in found}
        self.results = [
            replace(result, instance=instances[result.model][result.object_id])
            if result.model
            else result
            for result in self.results
            if not result.model or result.object_id in instances[result.model]
        ]


def configure_optional_timeout(statement: Statement) -> Configure:
    return Configure({"statement_timeout": str(statement.optional_timeout_ms)}, cap_timeout=True)


def _query(statement, connection, messages):
    sql, params = messages.sql(statement) if messages else (statement.sql, statement.params)
    with connection.cursor() as cursor:
        cursor.execute(sql, params)
        while cursor.nextset():
            pass
        return statement.decode(cursor.fetchall())


def _perform(operation, connection, messages):
    if isinstance(operation, Statement):
        if operation.optional_timeout_ms is None:
            return _query(operation, connection, messages)
        try:
            if messages:
                # The statement and its local timeout share an implicit transaction.
                return _query(operation, connection, messages)
            # A savepoint restores the normal timeout and isolates a cancelled read.
            with transaction.atomic(using=connection.alias):
                _perform(configure_optional_timeout(operation), connection, None)
                rows = _query(operation, connection, None)
                transaction.set_rollback(True, using=connection.alias)
                return rows
        except OperationalError as error:
            if not query_cancelled(error):
                raise
            return None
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
        return provider_hits(operation)
    raise TypeError(f"Unknown search operation {operation!r}.")


def provider_hits(operation):
    """A provider's hits. A failure is logged and leaves the search incomplete instead of
    discarding the database results; hits that arrive after the deadline do not count."""
    try:
        hits = list(
            islice(
                operation.provider.search(
                    operation.query, operation.context, limit=operation.limit
                ),
                operation.limit,
            )
        )
    except Exception:
        logger.exception("Search provider %r failed.", operation.provider.key)
        return None
    if operation.deadline is not None and monotonic() > operation.deadline:
        logger.warning(
            "Search provider %r exceeded the search time budget.", operation.provider.key
        )
        return None
    return hits


def in_transaction(connection):
    """Whether statements on the connection run inside the caller's transaction, also when
    autocommit is off without an atomic block."""
    return connection.in_atomic_block or not connection.get_autocommit()


def execute(
    registry,
    query,
    context,
    *,
    models=None,
    filters=None,
    limit=20,
    using=None,
    options=None,
    strategies=None,
    include_providers=None,
    hydrate=False,
    embedding=None,
):
    prepared = prepare(registry, query, limit, options, using, models)
    if prepared is None:
        return SearchResponse([])
    query, options, using, sources = prepared
    connection = connections[using]
    try:
        access = resolve_access(registry, sources, context, using)
        policies = resolve_scopes(registry, without_hidden(sources, access), context, using)
    except (OperationalError, QueryCanceled) as error:
        if not query_cancelled(error):
            raise
        return SearchResponse([], complete=False)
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
        nested=in_transaction(connection),
        access=access,
    )
    if plan.empty:
        return plan.response()
    return run_plan(plan)


def run_plan(plan):
    """Run a plan on Django's connection for the plan's alias and return its results."""
    using = plan.using
    connection = connections[using]
    # Settings made inside the caller's transaction must be restored before returning.
    plan.nested = in_transaction(connection)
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
        if not query_cancelled(error):
            raise
        plan.complete = False
    return plan.response()


def deferred_providers(registry):
    return [provider for provider in registry.providers.values() if provider.deferred]


def deferred_hits(provider, query, context, limit):
    """A deferred provider's hits; a failing provider is logged and contributes none."""
    hits = provider_hits(ProviderCall(provider, query, context, limit))
    if hits is None:
        current_stats().failed_providers.append(provider.key)
    return hits or []


def rank_deferred(hits, limit):
    return sorted(hits, key=lambda hit: _sort_key(hit, {}))[:limit]


def execute_deferred(registry, query, context, limit):
    query, _ = _inputs(query, limit, None)
    if not query:
        return []
    hits = [
        hit
        for provider in deferred_providers(registry)
        for hit in _provider_results(
            provider, deferred_hits(provider, query, context, limit), limit
        )
    ]
    return rank_deferred(hits, limit)
