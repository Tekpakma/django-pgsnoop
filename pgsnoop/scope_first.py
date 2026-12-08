"""Bound the source-side candidate set before evaluating an expensive search tier."""

from dataclasses import replace

from django.db.models import TextField
from django.db.models.expressions import RawSQL

from .authorization import _needs_membership
from .statements import RESULT_ORDER, Statement, values_statement

_SCOPE_LIMIT = 128
_ORDER_BY = ", ".join(
    f'"{column[1:]}" DESC' if column.startswith("-") else f'"{column}"' for column in RESULT_ORDER
)


def scope_keys(scopes) -> tuple[str, tuple] | None:
    branches = []
    params: list[object] = []
    for model, (_, scope) in scopes.items():
        query = scope.query
        if _needs_membership(query) or query.select_for_update or query.distinct:
            return None
        if statement := values_statement(scope.order_by().values("pk")):
            branches.append(
                'SELECT %s::text COLLATE "C", source.object_id::text COLLATE "C" '
                f"FROM ({statement.sql}) AS source(object_id)"
            )
            params.extend((model._meta.label_lower, *statement.params))
    if not branches:
        return None
    return " UNION ALL ".join(branches), tuple(params)


def keyed_documents(documents):
    return documents.filter(
        content_type=RawSQL("scope_key.content_type", (), output_field=TextField()),
        object_id=RawSQL("scope_key.object_id", (), output_field=TextField()),
    )


def scoped_statement(
    indexed: Statement, by_key: Statement, keys: tuple[str, tuple], limit: int
) -> Statement | None:
    """Dispatch a single rank query and return the scope decision with its rows."""
    keys_sql, keys_params = keys
    # A CTE must never shadow a relation used inside a policy or filter.
    inputs = (keys_sql.lower(), indexed.sql.lower(), by_key.sql.lower())
    if any(
        name in text for name in ("pgsnoop_scope_keys", "pgsnoop_scope_size") for text in inputs
    ):
        return None
    sql = f"""
        WITH pgsnoop_scope_keys(content_type, object_id) AS MATERIALIZED (
            SELECT * FROM ({keys_sql}) AS visible LIMIT %s
        ), pgsnoop_scope_size AS MATERIALIZED (
            SELECT count(*) > %s AS over_limit FROM pgsnoop_scope_keys
        )
        SELECT matches.*, pgsnoop_scope_size.over_limit
        FROM pgsnoop_scope_size LEFT JOIN LATERAL (
            (
                SELECT hit.*
                FROM (
                    SELECT DISTINCT content_type, object_id FROM pgsnoop_scope_keys
                    WHERE NOT (SELECT over_limit FROM pgsnoop_scope_size)
                ) AS scope_key
                CROSS JOIN LATERAL ({by_key.sql}) AS hit
                ORDER BY {_ORDER_BY} LIMIT %s
            ) UNION ALL (
                SELECT * FROM ({indexed.sql}) AS indexed
                WHERE (SELECT over_limit FROM pgsnoop_scope_size)
            )
        ) AS matches ON true
    """

    decode_matches = indexed.decode

    def decode(rows):
        # The outer join supplies the decision even when neither rank query returns a hit.
        matches = [row[:-1] for row in rows if row[0] is not None]
        return [rows[0][-1], *decode_matches(matches)]

    return replace(
        indexed,
        sql=sql,
        params=(
            *keys_params,
            _SCOPE_LIMIT + 1,
            _SCOPE_LIMIT,
            *by_key.params,
            limit,
            *indexed.params,
        ),
        decode=decode,
        scoped=True,
    )
