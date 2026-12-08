from contextlib import asynccontextmanager, nullcontext

from asgiref.sync import sync_to_async
from django.contrib.postgres.fields import ArrayField
from django.core.exceptions import ImproperlyConfigured
from django.db import connections, transaction
from django.db.models import (
    BooleanField,
    Case,
    Exists,
    Expression,
    OuterRef,
    Q,
    QuerySet,
    Subquery,
    TextField,
    Value,
    When,
)
from django.db.models.expressions import (
    Col,
    CombinedExpression,
    ExpressionWrapper,
    NegatedExpression,
    Ref,
    ResolvedOuterRef,
)
from django.db.models.functions import Cast
from django.db.models.lookups import Exact, In
from django.db.models.sql.where import WhereNode

from .models import OutboxEvent
from .statements import Statement, values_statement


def query_cancelled(error):
    return (
        getattr(error, "sqlstate", None) == "57014"
        or getattr(error.__cause__, "sqlstate", None) == "57014"
    )


def _policy_savepoint(using):
    connection = connections[using]
    if connection.in_atomic_block or (
        connection.connection is not None and not connection.get_autocommit()
    ):
        return transaction.atomic(using=using)
    return nullcontext()


def resolve_scopes(registry, sources, context, using):
    # A policy may query permissions before returning the lazy source queryset.
    # Isolate cancellation of that query from the caller's existing transaction.
    with _policy_savepoint(using) if sources else nullcontext():
        return {
            model: registry.indexes[model].scope_queryset(source, context)
            for model, source in sources.items()
        }


def _allowed_keys(index, any_of, all_of):
    """Validate an index's allowed and required keys: (frozenset or None, frozenset)."""

    def keys(values, name):
        if isinstance(values, (str, bytes)) or not all(type(key) is str for key in values):
            raise TypeError(f"{type(index).__name__}.{name}() must return a collection of strings.")
        return frozenset(values)

    return (
        None if any_of is None else keys(any_of, "access_keys"),
        keys(all_of, "required_access_keys"),
    )


def resolve_access(registry, models, context, using):
    """The allowed and required keys per model of the indexes that declare access keys."""
    keyed = [model for model in models if registry.indexes[model].access_key_fields()]
    with _policy_savepoint(using) if keyed else nullcontext():
        return {
            model: _allowed_keys(
                index := registry.indexes[model],
                index.access_keys(context),
                index.required_access_keys(context),
            )
            for model in keyed
        }


async def aresolve_access(registry, models, context, using, *, thread_bound):
    keyed = [model for model in models if registry.indexes[model].access_key_fields()]
    guard = _async_policy_savepoint(using) if keyed and thread_bound else nullcontext()
    access = {}
    async with guard:
        for model in keyed:
            index = registry.indexes[model]
            access[model] = _allowed_keys(
                index, await index.aaccess_keys(context), index.required_access_keys(context)
            )
    return access


def without_hidden(sources, access):
    """Leave out models whose context may see no key; their policy is never evaluated."""
    return {
        model: source
        for model, source in sources.items()
        if model not in access or access[model][0] is None or access[model][0]
    }


@asynccontextmanager
async def _async_policy_savepoint(using):
    guard = await sync_to_async(_policy_savepoint)(using)
    if isinstance(guard, nullcontext):
        yield
        return
    await sync_to_async(guard.__enter__)()
    try:
        yield
    except BaseException as error:
        await sync_to_async(guard.__exit__)(type(error), error, error.__traceback__)
        raise
    else:
        await sync_to_async(guard.__exit__)(None, None, None)


async def aresolve_scopes(registry, sources, context, using, *, thread_bound):
    guard = _async_policy_savepoint(using) if sources and thread_bound else nullcontext()
    async with guard:
        return {
            model: await registry.indexes[model].ascope_queryset(source, context)
            for model, source in sources.items()
        }


class CompiledFilter(Expression):
    """A WHERE clause compiled once and reused by queries on the same base table alias."""

    conditional = True
    output_field = BooleanField()

    def __init__(self, sql, params, alias):
        super().__init__()
        self.sql, self.params, self.alias = sql, tuple(params), alias

    def as_sql(self, compiler, connection):
        if compiler.query.base_table != self.alias:
            raise ValueError("A compiled search filter cannot be used inside a subquery.")
        return f"({self.sql})", self.params


def compiled_filter(queryset):
    """Compile a queryset's WHERE clause once. Raises EmptyResultSet if it cannot match."""
    query = queryset.query
    sql, params = query.get_compiler(queryset.db).compile(query.where)
    return CompiledFilter(sql, params, query.base_table)


def checked_queryset(queryset, model, using):
    if not isinstance(queryset, QuerySet) or queryset.model is not model or queryset.db != using:
        raise ImproperlyConfigured(
            "Search policies and filters must return a queryset for the requested model "
            "on the search alias."
        )
    return queryset


def _keeps_rows(expression) -> bool:
    # Whether the expression yields one value per row, so that EXISTS dropping it from the
    # SELECT list cannot change the rows. Set-returning functions can hide in a plain Func
    # or RawSQL, so only Django's own scalar expressions qualify.
    if isinstance(expression, Subquery):
        return True
    kind = type(expression)
    if kind not in _SCALAR_EXPRESSIONS and not kind.__module__.startswith(_SCALAR_MODULES):
        return False
    if expression.contains_aggregate or expression.contains_over_clause:
        return False
    return all(
        _keeps_rows(source) for source in expression.get_source_expressions() if source is not None
    )


_SCALAR_EXPRESSIONS = frozenset(
    {
        Case,
        Col,
        CombinedExpression,
        ExpressionWrapper,
        NegatedExpression,
        Ref,
        ResolvedOuterRef,
        Value,
        When,
        WhereNode,
    }
)
_SCALAR_MODULES = ("django.db.models.functions.", "django.db.models.lookups")


def _needs_membership(query) -> bool:
    # Correlation can change the rows seen by windows and aggregates. EXISTS also
    # removes selected expressions, including functions that can change the row count.
    return (
        query.is_sliced
        or bool(query.combinator)
        or bool(query.distinct_fields)
        or query.group_by is not None
        or not all(_keeps_rows(annotation) for annotation in query.annotation_select.values())
        or bool(query.extra_select)
        or query.where.contains_over_clause
    )


def _key_position(query, connection):
    # Django has no ORM API for projecting a column from a derived table. Use the
    # compiler's SELECT order so deferred fields and window wrappers keep their shape.
    query = query.clone()
    selected, _, _ = query.get_compiler(connection=connection).get_select()
    for position, (expression, _, _) in enumerate(selected):  # noqa: B007 - used after the loop
        if (
            isinstance(expression, Col)
            and expression.alias == query.base_table
            and expression.target is query.model._meta.pk
        ):
            break
    else:
        raise ImproperlyConfigured("Set-sensitive search querysets must select the model's PK.")
    for part in query.combined_queries:
        if part.model is not query.model:
            raise ImproperlyConfigured("Combined search querysets must use the same model.")
        if query.selected is not None and part.selected is None:
            part = part.clone()
            part.set_values(query.selected)
        if _key_position(part, connection) != position:
            raise ImproperlyConfigured("Combined search querysets must select the PK consistently.")
    return position


class _SelectedKeys(Subquery):
    """Project the PK outside the original SELECT, after it has chosen its rows."""

    template = "(SELECT allowed_pk FROM (%(subquery)s) AS pgsnoop_scope (%(columns)s))"

    def as_sql(self, compiler, connection, **extra_context):  # type: ignore[override]
        position = _key_position(self.query, connection)
        columns = ", ".join([*(f"col_{i}" for i in range(position)), "allowed_pk"])
        return super().as_sql(compiler, connection, columns=columns, **extra_context)


def queryset_keys(queryset):
    if not queryset.query.is_empty() and _needs_membership(queryset.query):
        return _SelectedKeys(queryset, output_field=queryset.model._meta.pk)
    return Subquery(queryset.values("pk"))


def authorized_documents(documents, scopes, filters, access=None):
    """Documents the scopes allow. For models in `access`, the stored access keys stand in
    for the policy; search confirms those results with `verification_statement()`."""
    access = access or {}
    predicate = Q(pk__in=[])
    # Keyed models with the same keys share one branch, so that a search over many of them
    # stays a short predicate that PostgreSQL evaluates cheaply on every candidate.
    keyed: dict[tuple, list[str]] = {}
    for model, (index, scope) in scopes.items():
        label = model._meta.label_lower
        pk = model._meta.pk
        outbox = index.synchronization == "outbox"
        if model in access and model not in filters:
            any_of, all_of = access[model]
            shape = (index.schema_version, any_of, all_of, outbox)
            keyed.setdefault(shape, []).append(label)
            continue
        branch = Q(content_type=label, schema_version=index.schema_version)
        if model in access:
            branch &= _key_filter(*access[model])
        # CASE protects integer and UUID casts across models in the same SQL statement.
        # Preserve the policy's chosen rows when adding a PK filter would change its semantics.
        elif _needs_membership(scope.query):
            source_pk = Case(When(content_type=label, then=Cast("object_id", pk)), output_field=pk)
            branch &= Q(In(source_pk, _SelectedKeys(scope, output_field=pk)))
        else:
            source_pk = Case(
                When(
                    Exact(OuterRef("content_type"), Value(label)),
                    then=Cast(OuterRef("object_id"), pk),
                ),
                output_field=pk,
            )
            branch &= Q(Exists(scope.filter(pk=source_pk)))
        if model in filters:
            source_pk = Case(When(content_type=label, then=Cast("object_id", pk)), output_field=pk)
            branch &= Q(In(source_pk, queryset_keys(filters[model])))
        if outbox:
            branch &= _not_pending(documents, label)
        predicate |= branch
    for (schema_version, any_of, all_of, outbox), labels in keyed.items():
        branch = Q(content_type__in=labels, schema_version=schema_version)
        branch &= _key_filter(any_of, all_of)
        if outbox:
            branch &= _not_pending(documents, OuterRef("content_type"))
        predicate |= branch
    return documents.filter(predicate)


def _key_filter(any_of, all_of):
    keys = Q()
    if any_of is not None:
        keys &= Q(access_keys__overlap=_Keys(any_of))
    if all_of:
        keys &= Q(access_keys__contains=_Keys(all_of))
    return keys


class _Keys(Expression):
    """Keys as one text[] parameter, so that the SQL is the same for any number of keys and
    a statement can be reused for another request."""

    output_field = ArrayField(TextField())

    def __init__(self, keys):
        super().__init__()
        self.keys = sorted(keys)

    def as_sql(self, compiler, connection):
        return "%s", [self.keys]


def _not_pending(documents, label):
    pending = OutboxEvent.objects.using(documents.db).filter(
        content_type=label, object_id=OuterRef("object_id")
    )
    return Q(~Exists(pending))


def verification_statement(scopes, wanted, using):
    """One statement that returns the (label, object ID) pairs among `wanted`, a mapping of
    model to object IDs, that the live policies still allow, like hydration checks them."""
    branches: list[str] = []
    params: list[object] = []
    for model, ids in wanted.items():
        _, scope = scopes[model]
        if _needs_membership(scope.query) or scope.query.select_for_update:
            source = (
                model._base_manager.using(using)
                .filter(pk__in=ids)
                .filter(pk__in=queryset_keys(scope))
            )
        else:
            source = scope.filter(pk__in=ids)
        statement = values_statement(source.order_by().values("pk"))
        if statement is None:
            continue
        branches.append(
            f"SELECT %s::text, verified.pk::text FROM ({statement.sql}) AS verified(pk)"
        )
        params.extend((model._meta.label_lower, *statement.params))
    if not branches:
        return None
    return Statement(
        " UNION ALL ".join(branches), tuple(params), lambda rows: [tuple(row) for row in rows]
    )
