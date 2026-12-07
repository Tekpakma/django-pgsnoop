"""Compile querysets once and decode raw rows the way Django's iterables do.

Compilation and decoding never touch a connection, so the same statements can run on
Django's synchronous connection or on a native asyncio connection.
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from django.core.exceptions import EmptyResultSet

RESULT_ORDER = ("-_score", "-_priority", "content_type", "object_id")


@dataclass(frozen=True, slots=True)
class Statement:
    sql: str
    params: tuple[Any, ...]
    decode: Callable[[Sequence[Sequence[Any]]], list[Any]]
    # A capped read can return None on cancellation while the transaction remains usable.
    optional_timeout_ms: int | None = None


def _compile(queryset):
    compiler = queryset.query.get_compiler(queryset.db)
    sql, params = compiler.as_sql()
    return compiler, sql, tuple(params)


def _converted(compiler, rows):
    if compiler.has_extra_select:
        rows = [row[: compiler.col_count] for row in rows]
    return compiler.results_iter([rows])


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

    def decode(rows):
        return [dict(zip(names, row, strict=True)) for row in _converted(compiler, rows)]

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
