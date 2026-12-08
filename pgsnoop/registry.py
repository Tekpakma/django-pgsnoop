from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from typing import TYPE_CHECKING, ClassVar, Generic, Literal, TypedDict, TypeVar, Unpack
from urllib.parse import quote

from django.db.models import Model, QuerySet

from .fields import AccessKey, StoredField, TextField
from .observability import observe
from .types import (
    RenderedDocument,
    SearchContext,
    SearchOptions,
    SearchProvider,
    SearchResponse,
    SearchResult,
)

if TYPE_CHECKING:
    from .strategies import SearchStrategy

ModelT = TypeVar("ModelT", bound=Model)
IndexT = TypeVar("IndexT", bound="SearchIndex")


class _SearchArguments(TypedDict, total=False):
    models: Iterable[type[Model]] | None
    filters: Mapping[type[Model], QuerySet] | None
    limit: int
    using: str | None
    options: SearchOptions | None
    strategies: Sequence["SearchStrategy"] | None
    include_providers: bool | None
    hydrate: bool
    embedding: Sequence[float] | None


class SearchIndex(Generic[ModelT]):
    """How one model is indexed and who may see its objects. Subclass it, declare fields as
    class attributes and register it with `@search.register(Model)`.

    `synchronization` is `"trigger"` (SQL triggers, the default) or `"outbox"` (Python
    rendering by workers). `dependencies` lists forward foreign key paths the fields read.
    Bump `schema_version` when indexed fields change. `priority` breaks ties between
    models; `group` names the result group (the model label by default). `AccessKey`
    attributes and `access_keys()` let search authorize with stored keys instead of the
    compiled policy; results are still confirmed with `scope_queryset()`.
    """

    synchronization: ClassVar[Literal["trigger", "outbox"]] = "trigger"
    dependencies: ClassVar[tuple[str, ...]] = ()
    schema_version: ClassVar[int] = 1
    priority: ClassVar[int] = 0
    group: ClassVar[str | None] = None
    # For example "/servers/{object_id}". Override url_for() for anything else.
    url_pattern: ClassVar[str | None] = None
    # Manager whose queryset the policy narrows, by attribute name; None for the model's
    # default manager, so a manager that hides soft-deleted rows also hides them in search.
    manager: ClassVar[str | None] = None

    def url_for(self, object_id: str) -> str | None:
        """Return the link shown for a result of this index. The object ID is URL-encoded."""
        if self.url_pattern is None:
            return None
        return self.url_pattern.format(object_id=quote(str(object_id), safe=""))

    def source_queryset(self, model: type[ModelT], using: str) -> QuerySet[ModelT]:
        """The rows the policy starts from: all rows of the configured manager."""
        manager = model._default_manager if self.manager is None else getattr(model, self.manager)
        return manager.using(using).all()

    @classmethod
    def fields(cls) -> dict[str, TextField]:
        """The searched fields by attribute name, including inherited ones."""
        return cls._declared(TextField)

    @classmethod
    def stored_fields(cls) -> dict[str, StoredField]:
        """The fields returned in result metadata without being searched."""
        return cls._declared(StoredField)

    @classmethod
    def access_key_fields(cls) -> dict[str, AccessKey]:
        """The declared access keys by attribute name. An index that declares any
        authorizes search with `access_keys()` and confirms the final page live."""
        return cls._declared(AccessKey)

    @classmethod
    def _declared(cls, kind):
        fields = {}
        for base in reversed(cls.__mro__):
            for name, value in vars(base).items():
                if isinstance(value, kind):
                    fields[name] = value
                else:
                    fields.pop(name, None)
        return fields

    def scope_queryset(
        self, queryset: QuerySet[ModelT], context: SearchContext
    ) -> QuerySet[ModelT]:
        """Narrow `queryset` to the objects `context` may see. Return a lazy queryset on
        the same model and alias; search compiles it into SQL. The default allows nothing."""
        return queryset.none()

    async def ascope_queryset(
        self, queryset: QuerySet[ModelT], context: SearchContext
    ) -> QuerySet[ModelT]:
        """Async search entry point for policies. Await any lookups, then return a lazy
        queryset. The default calls scope_queryset(), which must not query the database."""
        return self.scope_queryset(queryset, context)

    def access_keys(self, context: SearchContext) -> Collection[str] | None:
        """For indexes that declare `AccessKey`s: the keys `context` may see. Search
        returns documents that carry at least one of them; None allows every document and an
        empty collection none. Build keys with the declared field, e.g.
        `self.group.key(pk)`. Search still confirms every returned object with
        `scope_queryset()`, so keys only make search faster and never grant visibility.
        The default allows nothing."""
        return ()

    async def aaccess_keys(self, context: SearchContext) -> Collection[str] | None:
        """Async search entry point for `access_keys()`, which it calls by default."""
        return self.access_keys(context)

    def required_access_keys(self, context: SearchContext) -> Collection[str]:
        """Keys a document must all carry to be found, to narrow the search to e.g. a
        chosen group without a queryset filter. Narrowing reads the stored keys, so in
        outbox mode it lags like other indexed values. It must not query the database.
        The default requires none."""
        return ()

    def render(self, instance: ModelT) -> RenderedDocument:
        """Project an instance for the outbox. Override it when values need Python logic."""

        def resolve(source):
            value = instance
            for part in source.split("__"):
                if value is None:
                    break
                value = getattr(value, part)
            return None if value is None else str(value)

        values = {name: resolve(field.source) for name, field in self.fields().items()}
        metadata = {
            name: value
            for name, field in self.stored_fields().items()
            if (value := resolve(field.source)) is not None
        }
        return RenderedDocument(values, metadata)


class SearchRegistry:
    """Registered indexes and providers. `pgsnoop.search` is the default registry."""

    def __init__(self) -> None:
        self.indexes: dict[type[Model], SearchIndex] = {}
        self.providers: dict[str, SearchProvider] = {}

    def register(self, model: type[ModelT]) -> Callable[[type[IndexT]], type[IndexT]]:
        """Class decorator that registers a `SearchIndex` subclass for `model`."""

        def decorator(index_class: type[IndexT]) -> type[IndexT]:
            if not issubclass(index_class, SearchIndex):
                raise TypeError("Register a SearchIndex subclass.")
            if model in self.indexes:
                raise ValueError(f"{model._meta.label} is already registered for search.")
            self.indexes[model] = index_class()
            return index_class

        return decorator

    def register_provider(self, provider: SearchProvider) -> None:
        """Add a non-model result source, such as pages or AI answers, under its unique key."""
        if not provider.key or provider.key in self.providers:
            raise ValueError("Search provider keys must be nonempty and unique.")
        self.providers[provider.key] = provider

    def search(
        self,
        *,
        query: str,
        context: SearchContext,
        models: Iterable[type[Model]] | None = None,
        filters: Mapping[type[Model], QuerySet] | None = None,
        limit: int = 20,
        using: str | None = None,
        options: SearchOptions | None = None,
        strategies: Sequence["SearchStrategy"] | None = None,
        include_providers: bool | None = None,
        hydrate: bool = False,
        embedding: Sequence[float] | None = None,
    ) -> list[SearchResult]:
        """Return the hits `context` may see, best first. See `search_response()` for
        whether the search finished within its time budget."""
        return self.search_response(
            query=query,
            context=context,
            models=models,
            filters=filters,
            limit=limit,
            using=using,
            options=options,
            strategies=strategies,
            include_providers=include_providers,
            hydrate=hydrate,
            embedding=embedding,
        ).results

    def search_response(
        self, *, query: str, context: SearchContext, **arguments: Unpack[_SearchArguments]
    ) -> SearchResponse:
        """Return ordered hits and whether the search finished within its budget."""
        from .engine import execute

        with observe("search") as stats:
            response = execute(self, query, context, **arguments)
            stats.results, stats.complete = len(response.results), response.complete
        return response

    def search_deferred(
        self, *, query: str, context: SearchContext, limit: int = 20
    ) -> list[SearchResult]:
        """Ask the deferred providers, such as AI answers, which normal searches skip."""
        from .engine import execute_deferred

        with observe("search_deferred") as stats:
            results = execute_deferred(self, query, context, limit)
            stats.results, stats.complete = len(results), not stats.failed_providers
        return results

    async def asearch(
        self,
        *,
        query: str,
        context: SearchContext,
        models: Iterable[type[Model]] | None = None,
        filters: Mapping[type[Model], QuerySet] | None = None,
        limit: int = 20,
        using: str | None = None,
        options: SearchOptions | None = None,
        strategies: Sequence["SearchStrategy"] | None = None,
        include_providers: bool | None = None,
        hydrate: bool = False,
        embedding: Sequence[float] | None = None,
    ) -> list[SearchResult]:
        """Search on pgsnoop's native async connections, without a thread hop."""
        response = await self.asearch_response(
            query=query,
            context=context,
            models=models,
            filters=filters,
            limit=limit,
            using=using,
            options=options,
            strategies=strategies,
            include_providers=include_providers,
            hydrate=hydrate,
            embedding=embedding,
        )
        return response.results

    async def asearch_response(
        self, *, query: str, context: SearchContext, **arguments: Unpack[_SearchArguments]
    ) -> SearchResponse:
        """Async search with completion status."""
        from .aio import aexecute

        with observe("search", asynchronous=True) as stats:
            response = await aexecute(self, query, context, **arguments)
            stats.results, stats.complete = len(response.results), response.complete
        return response

    async def asearch_deferred(
        self, *, query: str, context: SearchContext, limit: int = 20
    ) -> list[SearchResult]:
        """Ask the deferred providers; async providers run concurrently."""
        from .aio import aexecute_deferred

        with observe("search_deferred", asynchronous=True) as stats:
            results = await aexecute_deferred(self, query, context, limit)
            stats.results, stats.complete = len(results), not stats.failed_providers
        return results

    def lookup(
        self,
        *,
        references: Iterable[tuple[type[Model] | str, object]],
        context: SearchContext,
        using: str | None = None,
    ) -> list[SearchResult]:
        """Return indexed objects by (model or "app.model" label, object ID), in the given order,
        with their current title and metadata. Objects the context may not see are left out.
        Raises LookupTimeout if PostgreSQL cancels the read.
        """
        from .lookup import lookup

        return lookup(self, references, context, using)

    async def alookup(
        self,
        *,
        references: Iterable[tuple[type[Model] | str, object]],
        context: SearchContext,
        using: str | None = None,
    ) -> list[SearchResult]:
        """Async `lookup()`."""
        from .lookup import alookup

        return await alookup(self, references, context, using)


search = SearchRegistry()
