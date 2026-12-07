# Async search

Await the async variants from ASGI views or async GraphQL resolvers. They need no extra packages; the `async` extra is kept for compatibility.

```python
results = await search.asearch(query="CP-1234", context=SearchContext(request=request))
answers = await search.asearch_deferred(query="CP-1234", context=SearchContext(request=request))
```

`asearch()`, `asearch_response()`, `asearch_deferred()` and `alookup()` take the same arguments as their synchronous counterparts, see [Search](search.md).

## Native mode

Django’s async ORM still runs queries in a thread and has no async transactions. `asearch()` runs the same search plan on psycopg async connections instead, with no thread hop. They use the connection settings of the search alias, including PgBouncer options, time zone, role, and isolation level.

Async search opens its own connections, so it reads committed data only and cannot see writes from an open Django transaction.

## Connection pools

Each event loop keeps its own small pool without background tasks. Configure it with `PGSNOOP_ASYNC_POOL`, which defaults to `{"max_size": 10, "max_idle": 300}`: at most ten connections per loop and alias, and idle connections are replaced after 300 seconds.

```python
PGSNOOP_ASYNC_POOL = {"max_size": 10, "max_idle": 300}
```

The pool closes with its event loop, so `asyncio.run()` and `async_to_sync()` calls from WSGI views or task workers leave no connections behind; a long-lived ASGI server can also call `await pgsnoop.aio.aclose()` at shutdown.

```python
import pgsnoop.aio


async def on_shutdown():
    await pgsnoop.aio.aclose()
```

`aclose()` closes the pools opened on the running event loop.

Waiting for a free connection and connecting count against the search time budget; a search that cannot get one in time returns an incomplete response. Pooled connections are not health-checked on checkout. When one turns out to be closed, search discards the idle connections and retries once within the same budget.

## Thread mode for tests

Set `PGSNOOP_ASYNC_MODE = "thread"` in test settings: `asearch()` then runs the same plan on Django’s connection in its worker thread and sees the test’s transaction, so `TestCase` works. Native mode tests need `TransactionTestCase`.

```python
PGSNOOP_ASYNC_MODE = "thread"  # The default is "native".
```

## Event loops

On Windows, psycopg requires a selector event loop.

Native async search runs on asyncio and on uvloop, for example under uvicorn with uvloop installed; the test suite runs on both. Trio is not supported, because psycopg's async connections need an asyncio event loop.

## Policies and providers

Policies and providers keep their synchronous interfaces. Override `async def ascope_queryset(queryset, context)` when a policy must await data before it returns its lazy queryset. The default calls `scope_queryset()`, which must not query the database in an async context.

```python
@search.register(Customer)
class CustomerSearch(SearchIndex[Customer]):
    title = TextField("name")

    async def ascope_queryset(self, queryset, context):
        team_ids = [team.pk async for team in context.attributes["user"].teams.all()]
        return queryset.filter(team__in=team_ids)
```

Providers can define `asearch(query, context, *, limit)` as a coroutine or an async generator. Async search runs a provider’s `search()` in Django’s sync thread otherwise, so sync providers run one after another; `asearch_deferred()` runs async deferred providers concurrently. A provider that raises or outlasts the search time budget is logged on the `pgsnoop` logger and skipped, and the response is marked incomplete; the database results stay. With `hydrate=True`, async search loads instances on the same async connection.
