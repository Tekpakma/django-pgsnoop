# Performance

## Time budget

Search defaults to 20 results, with a configurable maximum of 100, a query length limit of 256 characters, and a 100 ms database query budget. Budget exhaustion can return partial results, and optional hydration can be incomplete. The budget limits PostgreSQL statements and later strategy execution. To save a round trip per tier, search re-arms the statement timeout only after a tenth of the budget, up to 10 ms, has passed, so a statement can exceed the budget by at most that amount. Connection setup, Python policy code, and inline provider work can add time.

Use `SearchResponse.complete` to detect an exhausted budget, see [Completion status](search.md#completion-status). For application monitoring, count `SearchResponse.complete=False` alongside latency and count lookup timeouts independently.

## Settings

```python
PGSNOOP_SEARCH_ALIAS = "search"
PGSNOOP_OPTIONS = {
    "max_limit": 50,
    "max_query_length": 256,
    "timeout_ms": 80,
    "work_mem_kb": 4096,
    "jit": False,
}
```

Use a dedicated alias connected to the same primary database and schema as the source and index. Read replicas can lag permission revocations. Querysets supplied in `filters` must use the chosen alias. Per-call `using=` and `options=SearchOptions(...)` override the defaults. Search settings are transaction-local and honor a shorter connection statement timeout. Outside a transaction, with Django’s default client-side parameter binding, each search statement carries its settings in the same message and runs as its own implicit transaction, so a selective search needs one round trip. Inside `atomic()` or with `server_side_binding`, search uses a transaction and restores the caller’s settings. Maintenance commands use `--database` to select the write connection.

All settings:

| Setting | Default | Meaning |
| --- | --- | --- |
| `PGSNOOP_SEARCH_ALIAS` | `"default"` | Database alias for search and lookups. |
| `PGSNOOP_OPTIONS` | `{}` | Default `SearchOptions` values, see [Options](search.md#options). |
| `PGSNOOP_LOOKUP_TIMEOUT_MS` | `100` | Statement timeout of reference lookups, see [Lookup by reference](search.md#lookup-by-reference). |
| `PGSNOOP_ASYNC_POOL` | `{"max_size": 10, "max_idle": 300}` | Per-event-loop connection pool, see [Connection pools](async.md#connection-pools). `min_size` is ignored; other keys raise `ImproperlyConfigured`. |
| `PGSNOOP_ASYNC_MODE` | `"native"` | `"thread"` runs async search on Django's connection, see [Thread mode](async.md#thread-mode-for-tests). |

## Measured results

On PostgreSQL 15.2 and Django 5.2.19, a warm local run over 120,003 documents measured 3.8–15.7 ms p95 for selective queries and misses, and 40.8 ms for broad full-text search. The plans used the keyword and title B-trees and the full-text and trigram GIN indexes. The broad term matched about 54,000 documents before authorization and ranking. These figures come from one client and one permission scope with JIT disabled. Measure with your data, policies, and traffic before setting a production latency target.

A separate 20,000-embedding run used HNSW for the authorized semantic shortlist.

The [technical README](https://github.com/Tekpakma/django-pgsnoop/blob/main/TECHNICAL.md#performance-and-release-verification) reports the command-palette, Wagtail and session-tuning measurements. [Testing](testing.md#benchmark) shows how to run the benchmarks.
