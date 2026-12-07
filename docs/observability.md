# Observability

Every search reports what it did, for metrics and tracing. Neither contains the search text, the context, or result titles.

## Metrics

`pgsnoop.observability.search_completed` is a Django signal sent after every search that returned, from the thread or task that ran it. Its `stats` argument is a `SearchStats`:

| Field | Meaning |
| --- | --- |
| `kind` | `"search"` for `search()`, `search_response()` and their async variants; `"search_deferred"` for the deferred searches. Also the signal's `sender`. |
| `asynchronous` | Whether the search ran through an async entry point, in native or thread mode. |
| `duration_ms` | Wall time of the whole search, including policy resolution, connection waits, providers and hydration. |
| `statements` | SQL statements the search ran. Settings travel with the statements and are not counted. |
| `tier_ms` | The wall time of each tier that ran, by tier number, including its providers. |
| `results` | Returned hits. |
| `complete` | False when the time budget ran out or a provider failed; the same value as `SearchResponse.complete`. |
| `failed_providers` | Keys of providers that raised or ran out of time. |

For example, with `prometheus_client`:

```python
from prometheus_client import Counter, Histogram

from pgsnoop.observability import search_completed

SEARCH_SECONDS = Histogram("pgsnoop_search_seconds", "Search latency", ["kind"])
INCOMPLETE = Counter("pgsnoop_search_incomplete_total", "Incomplete searches", ["kind"])
PROVIDER_FAILURES = Counter("pgsnoop_provider_failures_total", "Failed providers", ["provider"])


def record(sender, stats, **kwargs):
    SEARCH_SECONDS.labels(stats.kind).observe(stats.duration_ms / 1000)
    if not stats.complete:
        INCOMPLETE.labels(stats.kind).inc()
    for key in stats.failed_providers:
        PROVIDER_FAILURES.labels(key).inc()


search_completed.connect(record)
```

Receivers run synchronously after each search, so keep them cheap. An exception in a receiver is logged on the `pgsnoop` logger and does not affect the search. A search that raises, for example on an invalid limit, sends no signal.

A rising share of incomplete searches means the time budget is too tight for the load, see [Performance](performance.md). Provider failures are also logged on the `pgsnoop` logger.

## Tracing

With `opentelemetry-api` installed, for example through the `otel` extra, every search records a span named `pgsnoop.search` or `pgsnoop.search_deferred` with the tracer `pgsnoop`. It is a child of the current span, so it appears under the request span of an instrumented Django app. Configure an OpenTelemetry SDK and exporter as usual; without one, the API's no-op tracer records nothing.

| Attribute | Value |
| --- | --- |
| `pgsnoop.asynchronous` | As in `SearchStats`. |
| `pgsnoop.statements` | As in `SearchStats`. |
| `pgsnoop.results` | As in `SearchStats`. |
| `pgsnoop.complete` | As in `SearchStats`. |
| `pgsnoop.tiers` | The tiers that ran, in order. |
| `pgsnoop.tier.<tier>.ms` | The wall time of one tier, for example `pgsnoop.tier.50.ms`. |
| `pgsnoop.failed_providers` | Present when a provider failed. |

A search that raises records the exception on its span and sets the error status.
