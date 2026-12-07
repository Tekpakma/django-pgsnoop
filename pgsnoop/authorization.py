from contextlib import asynccontextmanager, nullcontext

from asgiref.sync import sync_to_async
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
    Value,
    When,
)
from django.db.models.expressions import Col
from django.db.models.functions import Cast
from django.db.models.lookups import Exact, In

from .models import OutboxEvent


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


def _needs_membership(query) -> bool:
    # Correlation can change the rows seen by windows and aggregates. EXISTS also
    # removes selected expressions, including functions that can change the row count.
    return (
        query.is_sliced
        or bool(query.combinator)
        or bool(query.distinct_fields)
        or query.group_by is not None
        or bool(query.annotation_select)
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


def authorized_documents(documents, scopes, filters):
    predicate = Q(pk__in=[])
    for model, (index, scope) in scopes.items():
        label = model._meta.label_lower
        pk = model._meta.pk
        branch = Q(content_type=label, schema_version=index.schema_version)
        # CASE protects integer and UUID casts across models in the same SQL statement.
        # Preserve the policy's chosen rows when adding a PK filter would change its semantics.
        if _needs_membership(scope.query):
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
        if index.synchronization == "outbox":
            pending = OutboxEvent.objects.using(documents.db).filter(
                content_type=label, object_id=OuterRef("object_id")
            )
            branch &= Q(~Exists(pending))
        predicate |= branch
    return documents.filter(predicate)
