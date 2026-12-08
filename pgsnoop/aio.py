"""Native asyncio search on psycopg connection pools built from Django's DATABASES.

Django's ORM still runs async queries in threads and has no async transactions. This
module runs the same search plan as `engine.execute` on psycopg async connections, pooled
per event loop.
"""

import asyncio
import sys
import weakref
from contextlib import aclosing, asynccontextmanager
from itertools import islice
from time import monotonic

import psycopg
from asgiref.sync import sync_to_async
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db import OperationalError, connections
from psycopg import sql

from .authorization import aresolve_access, aresolve_scopes, query_cancelled, without_hidden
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
    logger,
    prepare,
    rank_deferred,
    run_plan,
)
from .observability import current_stats
from .statements import Statement
from .types import SearchResponse

_pools: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict]" = weakref.WeakKeyDictionary()

_POOL_DEFAULTS = {"max_size": 10, "max_idle": 300.0}


class PoolTimeout(Exception):
    """No connection became available within the search time budget."""


class _LoopPool:
    """Connections of one event loop for one database alias.

    The pool runs no background tasks, so `asyncio.run()` and `async_to_sync()` always finish,
    and the loop's shutdown of async generators closes the idle connections.
    """

    def __init__(self, alias):
        options = {**_POOL_DEFAULTS, **getattr(settings, "PGSNOOP_ASYNC_POOL", {})}
        options.pop("min_size", None)  # Accepted for compatibility; connections open on demand.
        unknown = options.keys() - _POOL_DEFAULTS.keys()
        if unknown:
            raise ImproperlyConfigured(
                f"Unknown PGSNOOP_ASYNC_POOL options: {', '.join(sorted(unknown))}."
            )
        self.alias = alias
        self.max_idle = float(options["max_idle"])
        self.slots = asyncio.Semaphore(int(options["max_size"]))
        self.idle: list[tuple[psycopg.AsyncConnection, float]] = []
        self.closed = False

    async def _connect(self):
        wrapper = connections[self.alias]
        options = wrapper.settings_dict["OPTIONS"]
        kwargs = wrapper.get_connection_params()
        kwargs["cursor_factory"] = (
            psycopg.AsyncClientCursor
            if client_side_binding(wrapper.settings_dict)
            else psycopg.AsyncCursor
        )
        connection = await psycopg.AsyncConnection.connect(**kwargs)
        try:
            # Mirror the session state Django gives its own connections.
            await connection.set_autocommit(True)
            isolation_level = options.get("isolation_level")
            if isolation_level is not None:
                await connection.set_isolation_level(psycopg.IsolationLevel(isolation_level))
            timezone_name = wrapper.timezone_name
            if timezone_name and connection.info.parameter_status("TimeZone") != timezone_name:
                await connection.execute(
                    "SELECT set_config('TimeZone', %s, false)", [timezone_name]
                )
            if role := options.get("assume_role"):
                await connection.execute(sql.SQL("SET ROLE {}").format(sql.Literal(role)))
        except BaseException:
            await connection.close()
            raise
        return connection

    async def _checkout(self):
        await self.slots.acquire()
        try:
            while self.idle:
                connection, returned_at = self.idle.pop()
                if connection.closed or monotonic() - returned_at > self.max_idle:
                    await connection.close()
                    continue
                return connection
            return await self._connect()
        except BaseException:
            self.slots.release()
            raise

    @asynccontextmanager
    async def connection(self, within=None):
        """A connection for the block; waiting and connecting must finish `within` seconds."""
        if self.closed:
            raise RuntimeError("The search connection pool is closed.")
        try:
            connection = await asyncio.wait_for(self._checkout(), within)
        except TimeoutError:
            raise PoolTimeout from None
        try:
            yield connection
        finally:
            reusable = (
                not self.closed
                and not connection.closed
                and not connection.broken
                and connection.info.transaction_status == psycopg.pq.TransactionStatus.IDLE
            )
            if reusable:
                self.idle.append((connection, monotonic()))
            else:
                await connection.close()
            self.slots.release()

    async def check(self):
        """Discard idle connections, for example after the server closed one of them."""
        idle, self.idle = self.idle, []
        for connection, _ in idle:
            await connection.close()

    async def close(self):
        self.closed = True
        await self.check()


async def _closing(pool):
    """Closes the pool when its event loop finalizes its async generators.

    `asyncio.run()` and asgiref's `async_to_sync` do that before they close the loop, so pools
    of short-lived loops (WSGI views, task workers) leave no connections open.
    """
    try:
        yield
    finally:
        await pool.close()
        loop_pools = _pools.get(asyncio.get_running_loop(), {})
        for alias, (entry, _) in list(loop_pools.items()):
            if entry is pool:
                del loop_pools[alias]


async def _pool(alias):
    loop = asyncio.get_running_loop()
    if sys.platform == "win32" and isinstance(loop, asyncio.ProactorEventLoop):
        raise RuntimeError(
            "psycopg async connections need a selector event loop on Windows, for example "
            "asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())."
        )
    pools = _pools.setdefault(loop, {})
    entry = pools.get(alias)
    if entry is None:
        pool = _LoopPool(alias)
        closer = _closing(pool)
        # Starting the generator registers it with the loop's shutdown of async generators.
        await anext(closer)
        entry = pools[alias] = (pool, closer)
    return entry[0]


async def aclose() -> None:
    """Close the pools opened on the running event loop, for example at ASGI shutdown."""
    entries = _pools.pop(asyncio.get_running_loop(), {})
    await asyncio.gather(*(closer.aclose() for _, closer in entries.values()))


def _remaining(deadline):
    return None if deadline is None else max(deadline - monotonic(), 0)


async def _collect(operation: ProviderCall):
    provider, limit = operation.provider, operation.limit
    asearch = getattr(provider, "asearch", None)
    if asearch is None:
        # Django's sync thread, so ORM use in providers is safe; providers that should overlap
        # implement asearch().
        return await sync_to_async(
            lambda: list(
                islice(provider.search(operation.query, operation.context, limit=limit), limit)
            )
        )()
    hits = asearch(operation.query, operation.context, limit=limit)
    if hasattr(hits, "__aiter__"):
        collected = []
        async with aclosing(hits):
            async for hit in hits:
                collected.append(hit)
                if len(collected) >= limit:
                    break
        return collected
    return list(islice(await hits, limit))


async def _provider_hits(operation: ProviderCall):
    """A provider's hits, or None when it failed or ran out of the search's time."""
    key = operation.provider.key
    try:
        return await asyncio.wait_for(_collect(operation), _remaining(operation.deadline))
    except TimeoutError:
        logger.warning("Search provider %r exceeded the search time budget.", key)
    except Exception:
        logger.exception("Search provider %r failed.", key)
    return None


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
            access = await aresolve_access(
                registry, sources, context, using, thread_bound=thread_bound
            )
            policies = await aresolve_scopes(
                registry, without_hidden(sources, access), context, using, thread_bound=thread_bound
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
            access=access,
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
    deadline = plan.budget.end
    retried = False
    while True:
        connection = None
        try:
            # Waiting for a free connection counts against the search's time budget.
            async with pool.connection(within=_remaining(deadline)) as connection:
                await _run(plan, connection, combined)
            return plan.response()
        except PoolTimeout:
            plan.complete = False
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
        # The retry spends what is left of the original budget.
        plan.budget.end = deadline


async def aexecute_deferred(registry, query, context, limit):
    query, _ = _inputs(query, limit, None)
    if not query:
        return []
    providers = deferred_providers(registry)
    # Each provider fails or succeeds on its own; failures are logged and contribute nothing.
    batches = await asyncio.gather(
        *(_provider_hits(ProviderCall(provider, query, context, limit)) for provider in providers)
    )
    hits = [
        hit
        for provider, batch in zip(providers, batches, strict=True)
        for hit in _provider_results(provider, batch or [], limit)
    ]
    current_stats().failed_providers.extend(
        provider.key for provider, batch in zip(providers, batches, strict=True) if batch is None
    )
    return rank_deferred(hits, limit)
