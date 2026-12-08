"""Compile querysets once and decode raw rows the way Django's iterables do.

Compilation and decoding never touch a connection, so the same statements can run on
Django's synchronous connection or on a native asyncio connection.
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from django.core.exceptions import EmptyResultSet
from django.db import connections
from django.db.models import Value
from django.db.models.expressions import Col

RESULT_ORDER = ("-_score", "-_priority", "content_type", "object_id")


@dataclass(frozen=True, slots=True)
class Statement:
    sql: str
    params: tuple[Any, ...]
    decode: Callable[[Sequence[Sequence[Any]]], list[Any]]
    # A capped read can return None on cancellation while the transaction remains usable.
    optional_timeout_ms: int | None = None
    # The first decoded row is the scope-first decision, see scope_first.scoped_statement().
    scoped: bool = False


def _compile(queryset):
    compiler = queryset.query.get_compiler(queryset.db)
    sql, params = compiler.as_sql()
    return compiler, sql, tuple(params)


def _converted(compiler, rows):
    if compiler.has_extra_select:
        rows = [row[: compiler.col_count] for row in rows]
    return compiler.results_iter([rows])


def _converter(compiler, using):
    """Django's row conversion for the compiled columns, without keeping the query or
    connection.

    Statements can be cached across requests and threads, and the query holds the values of
    the request that compiled it while the connection belongs to the compiling thread.
    Converters of computed columns, such as a score, only read the output field, so they
    receive a stand-in instead of an expression that may hold the search text.
    """
    fields = [column[0] for column in compiler.select[: compiler.col_count]]
    if compiler.has_composite_fields(fields):  # pragma: no cover - not used by search
        return lambda rows: _converted(compiler, rows)
    converters = [
        (position, functions, expression if isinstance(expression, Col) else _stand_in(expression))
        for position, (functions, expression) in compiler.get_converters(fields).items()
    ]
    width = compiler.col_count if compiler.has_extra_select else None

    def convert(rows):
        if width is not None:
            rows = [row[:width] for row in rows]
        if not converters:
            return rows
        connection = connections[using]
        converted = []
        for row in rows:
            row = list(row)
            for position, functions, expression in converters:
                value = row[position]
                for function in functions:
                    value = function(value, expression, connection)
                row[position] = value
            converted.append(row)
        return converted

    return convert


def _stand_in(expression):
    return Value(None, output_field=expression.output_field)


def values_statement(queryset) -> Statement | None:
    """Compile a values() queryset. Returns None when it cannot match any row."""
    query = queryset.query
    try:
        compiler, sql, params = _compile(queryset)
    except EmptyResultSet:
        return None
    if selected := getattr(query, "selected", None):
        names = list(selected)
    else:
        names = [*query.extra_select, *query.values_select, *query.annotation_select]
    convert = _converter(compiler, queryset.db)

    def decode(rows):
        return [dict(zip(names, row, strict=True)) for row in convert(rows)]

    return Statement(sql, params, decode)


def instances_statement(queryset) -> Statement | None:
    """Compile a plain model queryset without select_related() or annotations."""
    try:
        compiler, sql, params = _compile(queryset)
    except EmptyResultSet:
        return None
    klass_info = compiler.klass_info
    start, end = klass_info["select_fields"][0], klass_info["select_fields"][-1] + 1
    init_list = [column[0].target.attname for column in compiler.select[start:end]]
    model, db = klass_info["model"], queryset.db

    def decode(rows):
        return [model.from_db(db, init_list, row[start:end]) for row in _converted(compiler, rows)]

    return Statement(sql, params, decode)
