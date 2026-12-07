"""Native asyncio search on psycopg connection pools built from Django's DATABASES.

Django's ORM still runs async queries in threads and has no async transactions. This
module runs the same search plan as `engine.execute` on a psycopg `AsyncConnectionPool`.
"""

import asyncio
import sys
import weakref
from itertools import islice

import psycopg
from asgiref.sync import sync_to_async
from django.conf import settings
from django.db import OperationalError, connections
from psycopg import sql

from .authorization import aresolve_scopes, query_cancelled
from .engine import (
    Configure,
    Messages,
    ProviderCall,
    SearchPlan,
    _inputs,
    _provider_results,
    client_side_binding,
    configure_optional_timeout,
    configure_sql,
    deferred_providers,
    prepare,
    rank_deferred,
    run_plan,
)
from .statements import Statement
from .types import SearchResponse

_pools: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict]" = weakref.WeakKeyDictionary()


def _new_pool(alias):
    from psycopg_pool import AsyncConnectionPool

    wrapper = connections[alias]
    options = wrapper.settings_dict["OPTIONS"]
    kwargs = wrapper.get_connection_params()
    kwargs["cursor_factory"] = (
        psycopg.AsyncClientCursor
        if client_side_binding(wrapper.settings_dict)
        else psycopg.AsyncCursor
    )
    isolation_level = options.get("isolation_level")
    timezone_name = wrapper.timezone_name
    role = options.get("assume_role")

    async def configure(connection):
        # Mirror the session state Django gives its own connections.
        await connection.set_autocommit(True)
        if isolation_level is not None:
            await connection.set_isolation_level(psycopg.IsolationLevel(isolation_level))
        if timezone_name and connection.info.parameter_status("TimeZone") != timezone_name:
            await connection.execute("SELECT set_config('TimeZone', %s, false)", [timezone_name])
        if role:
            await connection.execute(sql.SQL("SET ROLE {}").format(sql.Literal(role)))

    pool_options = {"min_size": 1, "max_size": 10, **getattr(settings, "PGSNOOP_ASYNC_POOL", {})}
    return AsyncConnectionPool(
        kwargs=kwargs,
        configure=configure,
        open=False,
        name=f"pgsnoop-{alias}",
        **pool_options,
    )


async def _pool(alias):
    loop = asyncio.get_running_loop()
    if sys.platform == "win32" and isinstance(loop, asyncio.ProactorEventLoop):
        raise RuntimeError(
            "psycopg async connections need a selector event loop on Windows, for example "
            "asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())."
        )
    pools = _pools.setdefault(loop, {})
    pool = pools.get(alias)
    if pool is None:
        pool = pools[alias] = _new_pool(alias)
    if pool.closed:
        await pool.open()
    return pool


async def aclose():
    """Close the pools opened on the running event loop, for example at ASGI shutdown."""
    pools = _pools.pop(asyncio.get_running_loop(), {})
    await asyncio.gather(*(pool.close() for pool in pools.values()))


async def _provider_hits(operation: ProviderCall):
    provider, limit = operation.provider, operation.limit
    asearch = getattr(provider, "asearch", None)
    if asearch is None:
        return await sync_to_async(
            lambda: list(
                islice(provider.search(operation.query, operation.context, limit=limit), limit)
            )
        )()
    hits = asearch(operation.query, operation.context, limit=limit)
    if hasattr(hits, "__aiter__"):
        collected = []
        async for hit in hits:
            collected.append(hit)
            if len(collected) >= limit:
                break
        return collected
    return list(islice(await hits, limit))


async def _query(statement, connection, messages):
    sql_text, params = messages.sql(statement) if messages else (statement.sql, statement.params)
    async with connection.cursor() as cursor:
        await cursor.execute(sql_text, params)
        while cursor.nextset():
            pass
        return statement.decode(await cursor.fetchall())


async def _perform(operation, connection, messages):
    if isinstance(operation, Statement):
        if operation.optional_timeout_ms is None:
            return await _query(operation, connection, messages)
        try:
            if messages:
                return await _query(operation, connection, messages)
            async with connection.transaction(force_rollback=True):
                await _perform(configure_optional_timeout(operation), connection, None)
                return await _query(operation, connection, None)
        except psycopg.errors.QueryCanceled:
            return None
    if isinstance(operation, Configure):
        if messages:
            messages.configure(operation)
            return {}
        _, assign = configure_sql(operation)
        async with connection.cursor() as cursor:
            await cursor.execute(*assign)
        return {}
    if isinstance(operation, ProviderCall):
        return await _provider_hits(operation)
    raise TypeError(f"Unknown search operation {operation!r}.")


async def _drive(plan, connection, messages=None):
    steps = plan.steps()
    reply = None
    try:
        while True:
            reply = await _perform(steps.send(reply), connection, messages)
    except StopIteration:
        pass


async def _run(plan, connection, combined):
    try:
        if combined:
            # Pool connections are in autocommit mode: each message is its own transaction.
            await _drive(plan, connection, Messages())
        else:
            async with connection.transaction():
                await _drive(plan, connection)
    except psycopg.errors.QueryCanceled:
        plan.complete = False


async def aexecute(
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
    thread_bound = getattr(settings, "PGSNOOP_ASYNC_MODE", "native") == "thread"

    async def build():
        try:
            policies = await aresolve_scopes(
                registry, sources, context, using, thread_bound=thread_bound
            )
        except (OperationalError, psycopg.errors.QueryCanceled) as error:
            if not query_cancelled(error):
                raise
            return None
        return SearchPlan(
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
            nested=False,
        )

    plan = await build()
    if plan is None:
        return SearchResponse([], complete=False)
    if plan.empty:
        return plan.response()
    if not plan.uses_database:
        await _drive(plan, None)
        return plan.response()
    if thread_bound:
        # Django's connection in its worker thread, which sees the caller's open transaction.
        return await sync_to_async(run_plan)(plan)
    pool = await _pool(using)
    combined = client_side_binding(connections[using].settings_dict)
    retried = False
    while True:
        connection = None
        try:
            async with pool.connection() as connection:
                await _run(plan, connection, combined)
            return plan.response()
        except psycopg.OperationalError:
            # Pooled connections are handed out without a health check round trip. When
            # the server or a pooler closed one, drop every dead idle connection and retry.
            if retried or connection is None or not connection.broken:
                raise
            retried = True
            await pool.check()
        plan = await build()
        if plan is None:
            return SearchResponse([], complete=False)


async def aexecute_deferred(registry, query, context, limit):
    query, _ = _inputs(query, limit, None)
    if not query:
        return []
    providers = deferred_providers(registry)
    batches = await asyncio.gather(
        *(_provider_hits(ProviderCall(provider, query, context, limit)) for provider in providers)
    )
    hits = [
        hit
        for provider, batch in zip(providers, batches, strict=True)
        for hit in _provider_results(provider, batch, limit)
    ]
    return rank_deferred(hits, limit)
