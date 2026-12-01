from django.core.exceptions import ImproperlyConfigured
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
from django.db.models.functions import Cast
from django.db.models.lookups import Exact, In

from .models import OutboxEvent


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


def authorized_documents(documents, scopes, filters):
    predicate = Q(pk__in=[])
    for model, (index, scope) in scopes.items():
        label = model._meta.label_lower
        pk = model._meta.pk
        branch = Q(content_type=label, schema_version=index.schema_version)
        # CASE protects integer and UUID casts across models in the same SQL statement.
        # Preserve the policy’s chosen rows when adding a PK filter would change its semantics.
        if scope.query.is_sliced or scope.query.combinator or scope.query.distinct_fields:
            source_pk = Case(When(content_type=label, then=Cast("object_id", pk)), output_field=pk)
            branch &= Q(In(source_pk, Subquery(scope.values("pk"))))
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
            branch &= Q(In(source_pk, Subquery(filters[model].values("pk"))))
        if index.synchronization == "outbox":
            pending = OutboxEvent.objects.using(documents.db).filter(
                content_type=label, object_id=OuterRef("object_id")
            )
            branch &= Q(~Exists(pending))
        predicate |= branch
    return documents.filter(predicate)
