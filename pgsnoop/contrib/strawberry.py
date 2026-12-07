"""Strawberry GraphQL fields for search.

    import strawberry
    from pgsnoop.contrib.strawberry import deferred_search_field, search_field

    @strawberry.type
    class Query:
        search = search_field()
        ask = deferred_search_field()

The fields are async and run on pgsnoop's native async connections. The default context
loads the user with ``request.auser()``, which is safe in async code, and passes it to
policies as ``context.attributes["user"]``.
"""

from collections.abc import Awaitable, Callable, Iterable
from typing import Any, cast

import strawberry
from django.db.models import Model
from django.utils.functional import SimpleLazyObject, empty
from strawberry.scalars import JSON

from ..registry import SearchRegistry, search
from ..types import SearchContext, SearchResult


@strawberry.type(name="SearchResult", description="A search hit visible to the current user.")
class SearchHit:
    """The GraphQL ``SearchResult`` type: a ``pgsnoop.SearchResult`` without the instance."""

    object_id: str
    title: str
    description: str
    group: str
    tier: int
    score: float
    model: str | None
    provider: str | None
    url: str | None
    metadata: JSON

    @classmethod
    def from_result(cls, result: SearchResult) -> "SearchHit":
        """Convert a search result for GraphQL."""
        data = result.as_dict()
        return cls(
            object_id=data["object_id"],
            title=data["title"],
            description=data["description"],
            group=data["group"],
            tier=data["tier"],
            score=data["score"],
            model=data["model"],
            provider=data["provider"],
            url=data["url"],
            metadata=cast(JSON, data["metadata"]),
        )


def _request(info):
    context = info.context
    request = getattr(context, "request", None)
    if request is None and isinstance(context, dict):
        request = context.get("request")
    return request


async def request_context(info: strawberry.Info) -> SearchContext:
    """Build a SearchContext from the GraphQL request with the authenticated user loaded.

    A user that a view or middleware already resolved, for example from a DRF token, is
    used as is. A lazy session user is loaded with ``request.auser()``.
    """
    request = _request(info)
    user = getattr(request, "user", None)
    if (isinstance(user, SimpleLazyObject) and user._wrapped is empty) or user is None:
        auser = getattr(request, "auser", None)
        user = await auser() if auser is not None else None
    return SearchContext(request=request, attributes={"user": user})


ContextFactory = Callable[[strawberry.Info], Awaitable[SearchContext]]


def _checked_options(options):
    reserved = {"query", "limit", "context"} & options.keys()
    if reserved:
        raise TypeError(f"{', '.join(sorted(reserved))} are arguments of the field itself.")
    return options


def search_field(
    *,
    registry: SearchRegistry = search,
    models: Iterable[type[Model]] | None = None,
    context: ContextFactory = request_context,
    description: str = "Search everything the current user may see.",
    **options: Any,
):
    """Return an async field with `query` and `limit` arguments. Extra keyword arguments
    such as `hydrate=False` or `include_providers=True` are passed to asearch()."""
    selected = None if models is None else tuple(models)
    options = _checked_options(options)

    async def resolve(info: strawberry.Info, query: str, limit: int = 20) -> list[SearchHit]:
        results = await registry.asearch(
            query=query, context=await context(info), models=selected, limit=limit, **options
        )
        return [SearchHit.from_result(result) for result in results]

    return strawberry.field(resolver=resolve, description=description)


@strawberry.type(name="SearchResponse", description="Search hits and whether the search finished.")
class SearchResponseType:
    """The GraphQL ``SearchResponse`` type returned by ``search_response_field``."""

    hits: list[SearchHit]
    complete: bool = strawberry.field(
        description="False when the time budget ran out or a provider failed, so more hits may exist."
    )


def search_response_field(
    *,
    registry: SearchRegistry = search,
    models: Iterable[type[Model]] | None = None,
    context: ContextFactory = request_context,
    description: str = "Search everything the current user may see, with completion status.",
    **options: Any,
):
    """Like `search_field`, returning a `SearchResponse` with `hits` and `complete`."""
    selected = None if models is None else tuple(models)
    options = _checked_options(options)

    async def resolve(info: strawberry.Info, query: str, limit: int = 20) -> SearchResponseType:
        response = await registry.asearch_response(
            query=query, context=await context(info), models=selected, limit=limit, **options
        )
        return SearchResponseType(
            hits=[SearchHit.from_result(result) for result in response.results],
            complete=response.complete,
        )

    return strawberry.field(resolver=resolve, description=description)


def deferred_search_field(
    *,
    registry: SearchRegistry = search,
    context: ContextFactory = request_context,
    description: str = "Ask the deferred providers, such as AI answers.",
):
    """Return an async field with `query` and `limit` (default 5) that asks the deferred
    providers, such as AI answers, which the search fields skip."""

    async def resolve(info: strawberry.Info, query: str, limit: int = 5) -> list[SearchHit]:
        results = await registry.asearch_deferred(
            query=query, context=await context(info), limit=limit
        )
        return [SearchHit.from_result(result) for result in results]

    return strawberry.field(resolver=resolve, description=description)
