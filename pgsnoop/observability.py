"""Search metrics: a Django signal per finished search and optional OpenTelemetry spans.

Connect a receiver to `search_completed` to export metrics, for example to Prometheus:

    from pgsnoop.observability import search_completed

    def record(sender, stats, **kwargs):
        SEARCH_SECONDS.observe(stats.duration_ms / 1000)
        if not stats.complete:
            INCOMPLETE_SEARCHES.inc()

    search_completed.connect(record)

With `opentelemetry-api` installed (the `otel` extra) every search also records a span named
`pgsnoop.search` or `pgsnoop.search_deferred` with the same figures as attributes. Neither
contains the search text.
"""

import logging
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from time import monotonic
from typing import Any

from django.dispatch import Signal

try:
    from opentelemetry import trace as _trace
except ImportError:  # pragma: no cover - depends on the installed extras
    _trace = None  # type: ignore[assignment]

logger = logging.getLogger("pgsnoop")

search_completed = Signal()
"""Sent with `stats` (a `SearchStats`) after every search that returned, from the thread or
task that ran it. Receiver errors are logged and do not affect the search."""


@dataclass(slots=True)
class SearchStats:
    """What one search did.

    `kind` is `"search"` or `"search_deferred"`. `tier_ms` maps each tier that ran to its
    wall time in milliseconds, including database round trips and providers. `complete` is
    False when the time budget ran out or a provider failed; `failed_providers` lists the keys
    of providers that raised or ran out of time. `denied` counts candidates found through
    stored access keys that the live policy rejected, for example while keys still lag
    behind a move to another group. `statement_cache_hits` counts statements whose SQL came
    from the statement cache and `statement_cache_misses` those compiled and added to it.
    """

    kind: str = "search"
    asynchronous: bool = False
    duration_ms: float = 0.0
    statements: int = 0
    tier_ms: dict[int, float] = field(default_factory=dict)
    results: int = 0
    complete: bool = True
    failed_providers: list[str] = field(default_factory=list)
    denied: int = 0
    statement_cache_hits: int = 0
    statement_cache_misses: int = 0


_current: ContextVar[SearchStats | None] = ContextVar("pgsnoop_search_stats", default=None)


def current_stats() -> SearchStats:
    """The stats of the search running in this context, or a detached record."""
    return _current.get() or SearchStats()


def _attributes(stats: SearchStats) -> dict[str, Any]:
    attributes: dict[str, Any] = {
        "pgsnoop.asynchronous": stats.asynchronous,
        "pgsnoop.statements": stats.statements,
        "pgsnoop.results": stats.results,
        "pgsnoop.complete": stats.complete,
        "pgsnoop.tiers": list(stats.tier_ms),
    }
    if stats.failed_providers:
        attributes["pgsnoop.failed_providers"] = stats.failed_providers
    if stats.denied:
        attributes["pgsnoop.denied"] = stats.denied
    if stats.statement_cache_hits or stats.statement_cache_misses:
        attributes["pgsnoop.statement_cache.hits"] = stats.statement_cache_hits
        attributes["pgsnoop.statement_cache.misses"] = stats.statement_cache_misses
    for tier, elapsed in stats.tier_ms.items():
        attributes[f"pgsnoop.tier.{tier}.ms"] = elapsed
    return attributes


@contextmanager
def observe(kind: str, *, asynchronous: bool = False) -> Iterator[SearchStats]:
    """Record one search. The caller sets `results` and `complete` before leaving the block."""
    stats = SearchStats(kind=kind, asynchronous=asynchronous)
    with ExitStack() as stack:
        span = None
        if _trace is not None:
            tracer = _trace.get_tracer("pgsnoop")
            span = stack.enter_context(tracer.start_as_current_span(f"pgsnoop.{kind}"))
        token = _current.set(stats)
        started = monotonic()
        try:
            yield stats
        finally:
            _current.reset(token)
            stats.duration_ms = (monotonic() - started) * 1000
            if span is not None:
                span.set_attributes(_attributes(stats))
    for receiver, result in search_completed.send_robust(sender=kind, stats=stats):
        if isinstance(result, Exception):
            logger.error("Search metrics receiver %r failed.", receiver, exc_info=result)
