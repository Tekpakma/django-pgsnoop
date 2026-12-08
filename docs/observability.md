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
| `denied` | Results of indexes with [access keys](authorization.md#live-verification) that the live policy rejected at verification, for example while their keys lag behind a move. |
| `statement_cache_hits` | Statements whose SQL came from the [statement cache](performance.md#statement-cache). |
| `statement_cache_misses` | Statements compiled and added to the statement cache. Statements that cannot be cached count as neither. |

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
| `pgsnoop.denied` | Present when verification dropped results, as in `SearchStats`. |
| `pgsnoop.statement_cache.hits` | Present with `pgsnoop.statement_cache.misses` when the search used the statement cache, as in `SearchStats`. |

A search that raises records the exception on its span and sets the error status.

## Indexing lag

Outbox indexes lag behind their sources until a worker has run, see [Indexing](indexing.md#trigger-or-outbox). `pgsnoop.outbox.lag()` returns an `OutboxLag` for all registered outbox indexes in one query:

| Field | Meaning |
| --- | --- |
| `due` | Root events due now, including retries whose backoff has passed. Events a worker is rendering are leased and not due. |
| `related` | Related-row changes the worker has not yet expanded to root events. |
| `oldest_seconds` | Seconds since the oldest of them was queued, or `None` when nothing is waiting. |

```python
from prometheus_client import Gauge

from pgsnoop.outbox import lag

LAG = Gauge("pgsnoop_outbox_lag_seconds", "Age of the oldest pending indexing work")
LAG.set_function(lambda: lag().oldest_seconds or 0)
```

The age survives retries and new revisions of the same object, so it keeps growing while a worker is down or an event keeps failing. Alert on it when delayed indexing matters to the application. `pgsnoop_inspect --json` reports the same backlog per model, see [Operations](operations.md#workers-and-maintenance).
