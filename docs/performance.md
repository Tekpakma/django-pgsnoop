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

Server-side prepared statements let PostgreSQL reuse the parse and plan of repeated search statements, including the compiled policy SQL. Enable them on the search alias with `"OPTIONS": {"server_side_binding": True, "prepare_threshold": 5}`; native async search uses the same options. Each search then needs a transaction, so it costs one more round trip. On the loopback 120,000-document benchmark, selective searches and misses were 5–18% faster at p50, for example a miss went from 31.0 to 25.2 ms, and broad searches were unchanged. Identifier and title prefixes are matched as byte-order ranges, so a generic plan still uses their B-tree indexes. Forcing custom plans with `plan_cache_mode` removed the gain. Measure over your network before switching, because the extra round trip can outweigh the saved planning time. Behind PgBouncer in transaction pooling mode, prepared statements need PgBouncer 1.21 or later with `max_prepared_statements` set. With older poolers, keep the default client-side binding or set `"prepare_threshold": None`.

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
