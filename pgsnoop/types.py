from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any, Protocol, TypedDict

from django.db.models import Model
from django.http import HttpRequest


class Tier(IntEnum):
    """Result tiers in rank order: a lower tier always ranks before a higher one."""

    IDENTIFIER = 10
    IDENTIFIER_PREFIX = 20
    TITLE = 30
    TITLE_PREFIX = 40
    FULL_TEXT = 50
    FULL_TEXT_PREFIX = 55
    FUZZY = 60
    SEMANTIC = 70


@dataclass(frozen=True, slots=True)
class SearchContext:
    """Who searches: the request, if any, and facts the policies read, such as the user."""

    request: HttpRequest | None = None
    attributes: Mapping[str, Any] = field(default_factory=dict)


class SearchResultData(TypedDict):
    object_id: str
    title: str
    description: str
    group: str
    tier: int
    score: float
    metadata: dict[str, Any]
    model: str | None
    provider: str | None
    url: str | None


@dataclass(frozen=True, slots=True)
class SearchResult:
    """One hit. `model` is None for provider hits; `instance` is set with `hydrate=True`."""

    object_id: str
    title: str
    description: str
    group: str
    tier: int
    score: float
    metadata: Mapping[str, Any] = field(default_factory=dict)
    model: type[Model] | None = None
    instance: Model | None = None
    provider: str | None = None
    url: str | None = None

    def as_dict(self) -> SearchResultData:
        """Serialize public result fields without traversing a hydrated model instance."""
        return {
            "object_id": self.object_id,
            "title": self.title,
            "description": self.description,
            "group": self.group,
            "tier": int(self.tier),
            "score": self.score,
            "metadata": dict(self.metadata),
            "model": self.model._meta.label_lower if self.model else None,
            "provider": self.provider,
            "url": self.url,
        }


@dataclass(frozen=True, slots=True)
class SearchResponse:
    """Ordered results and whether all work necessary to fill the page completed."""

    results: list[SearchResult]
    complete: bool = True


class LookupTimeout(TimeoutError):
    """PostgreSQL cancelled a reference lookup before it could return authorized rows."""


@dataclass(frozen=True, slots=True)
class ProviderHit:
    """A hit from a provider. `key` identifies it within the provider; `score` must be a
    finite number, otherwise the hit is skipped."""

    key: str
    title: str
    description: str = ""
    url: str | None = None
    group: str | None = None
    score: float = 0.0
    metadata: Mapping[str, Any] = field(default_factory=dict)


class SearchProvider(Protocol):
    """A non-model result source.

    Providers may also define ``asearch(query, context, *, limit)`` as a coroutine that
    returns hits or as an async generator. Async searches use it when present and run
    ``search()`` in a worker thread otherwise.
    """

    key: str
    tier: int
    deferred: bool

    def search(self, query: str, context: SearchContext, *, limit: int) -> Iterable[ProviderHit]:
        """Yield unique authorized hits ordered by descending score and ascending key."""
        ...


@dataclass(frozen=True, slots=True)
class SearchOptions:
    """Limits and PostgreSQL settings of a search. `timeout_ms` is the whole search's time
    budget; `fuzzy_supplement_timeout_ms` caps fuzzy matching after earlier tiers found hits."""

    max_limit: int = 100
    max_query_length: int = 256
    timeout_ms: int = 100
    work_mem_kb: int | None = None
    jit: bool | None = None
    fuzzy_supplement_timeout_ms: int | None = 20

    def __post_init__(self):
        if min(self.max_limit, self.max_query_length, self.timeout_ms) < 1:
            raise ValueError("Search limits and timeout must be positive.")
        if self.max_query_length > 511:
            raise ValueError("Search text is limited to 511 characters.")
        if self.work_mem_kb is not None and self.work_mem_kb < 64:
            raise ValueError("PostgreSQL work_mem must be at least 64 kB.")
        if self.fuzzy_supplement_timeout_ms is not None and (
            type(self.fuzzy_supplement_timeout_ms) is not int
            or self.fuzzy_supplement_timeout_ms < 1
        ):
            raise ValueError("The supplemental fuzzy timeout must be a positive integer or None.")


@dataclass(frozen=True, slots=True)
class RenderedDocument:
    """What an outbox renderer returns: field values by name, and stored metadata."""

    values: Mapping[str, str | None]
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class SearchQueryInput:
    text: str
    embedding: Sequence[float] | None = None
