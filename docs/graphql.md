# GraphQL

pgsnoop provides async field helpers for [Strawberry](https://strawberry.rocks/). Install the `strawberry` extra, for example `pip install '.[strawberry]'` from a checkout, and add the fields to a query type.

```python
import strawberry
from pgsnoop.contrib.strawberry import deferred_search_field, search_field, search_response_field


@strawberry.type
class Query:
    search = search_field()
    search_response = search_response_field()
    ask = deferred_search_field()
```

The fields run on pgsnoop's native async connections, see [Async search](async.md).

## Fields

`search(query: String!, limit: Int = 20)` returns `SearchResult` objects with `objectId`, `title`, `description`, `group`, `tier`, `score`, `model`, `provider`, `url`, and JSON `metadata`.

`searchResponse` returns `{ hits, complete }`; `complete` is false when the time budget ran out or a provider failed, so a client can say that more results may exist.

`ask(query: String!, limit: Int = 5)` calls the deferred providers through `asearch_deferred()` and returns `SearchResult` objects.

```graphql
query {
  searchResponse(query: "CP-1234", limit: 10) {
    complete
    hits { objectId title model url metadata }
  }
}
```

## Context

The default context passes the user to policies as `context.attributes["user"]`. A user that the view already resolved, for example from a DRF token, is used as is, and a lazy session user is loaded with `request.auser()`. Pass `context=` with an async function of `info` to add request-scoped facts, such as group memberships loaded once per request.

```python
from pgsnoop import SearchContext
from pgsnoop.contrib.strawberry import request_context, search_field


async def search_context(info):
    base = await request_context(info)
    user = base.attributes["user"]
    groups = [group.pk async for group in user.groups.all()]
    return SearchContext(request=base.request, attributes={"user": user, "groups": groups})


@strawberry.type
class Query:
    search = search_field(context=search_context)
```

## Options

Other keyword arguments, such as `models=` or `include_providers=`, go to `asearch()`; `query`, `limit`, and `context` are the field's own arguments and are rejected there.

| Helper | Keyword arguments |
| --- | --- |
| `search_field()` | `registry`, `models`, `context`, `description`, and options passed to `asearch()` |
| `search_response_field()` | `registry`, `models`, `context`, `description`, and options passed to `asearch_response()` |
| `deferred_search_field()` | `registry`, `context`, `description` |
