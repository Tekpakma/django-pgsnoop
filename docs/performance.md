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

## Policies that join many tables

Search embeds the compiled policy of every requested model in each tier statement. With many models whose policies follow several foreign keys, compiling the policies in Python and planning each statement in PostgreSQL dominate the search, independently of the amount of data. [Access keys](authorization.md#access-keys) replace those policies in the tier statements with one comparison on an indexed column and check only the final page against the live policies.

`tests/benchmark_access.py` loads 71,500 documents of six models that reach a group through one to four foreign keys, one of them through two alternative paths, and searches as a member of five of 200 groups and as an administrator, with the default 100 ms budget. On a loopback PostgreSQL 19 server, median per search over 30 repetitions:

| Case | User | Planning per statement | Python | Total | Incomplete |
| --- | --- | ---: | ---: | ---: | ---: |
| Full text, compiled policies | member | 4.8 ms | 24.3 ms | 123.7 ms | 20 / 30 |
| Full text, access keys | member | 0.5 ms | 16.6 ms | 29.9 ms | 0 / 30 |
| Two words, compiled policies | member | 5.7 ms | 26.4 ms | 122.5 ms | 30 / 30 |
| Two words, access keys | member | 0.7 ms | 18.5 ms | 40.7 ms | 0 / 30 |
| Miss, compiled policies | member | 5.9 ms | 29.5 ms | 82.9 ms | 0 / 30 |
| Miss, access keys | member | 0.7 ms | 18.7 ms | 29.7 ms | 0 / 30 |
| Miss, compiled policies | administrator | 1.3 ms | 24.4 ms | 40.4 ms | 0 / 30 |
| Miss, access keys | administrator | 0.5 ms | 17.5 ms | 27.4 ms | 0 / 30 |

Compiling the authorization predicate of the six models took 10.2 ms with policies and 1.8 ms with keys; the remaining Python time builds the tier statements and is the same on both paths. The keys path runs one more statement, the verification, which took 0.15 ms to plan and 0.05 ms to run.

For a user who may see everything, the key predicate is nearly always true. With PostgreSQL's default `random_page_cost = 4`, a broad identifier prefix then switched from index lookups to a sequential scan of the document table and took 86 ms instead of 38 ms; with `random_page_cost = 1.1`, usual for SSDs and cached data, it took 27 ms instead of 41 ms. Check the plans of broad prefixes for unrestricted users when you introduce keys.

The [technical README](https://github.com/Tekpakma/django-pgsnoop/blob/main/TECHNICAL.md#performance-and-release-verification) reports the command-palette, Wagtail and session-tuning measurements. [Testing](testing.md#benchmark) shows how to run the benchmarks.
