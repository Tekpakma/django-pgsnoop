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

Server-side prepared statements let PostgreSQL reuse the parse and plan of repeated search statements, including the compiled policy SQL. Enable them on the search alias with `"OPTIONS": {"server_side_binding": True, "prepare_threshold": 5}`; native async search uses the same options. Each search then runs in a transaction, and its start, settings and commit add three to four round trips to a search of about six statements. Identifier and title prefixes are matched as byte-order ranges, so a generic plan still uses their B-tree indexes. Forcing custom plans with `plan_cache_mode` removes the gain. Whether prepared statements pay off depends on how long planning takes compared with a round trip:

- **Compiled policies.** Statements that embed policies joining several tables take 4–8 ms to plan. On the loopback 120,000-document benchmark, selective searches and misses were 5–18% faster at p50, for example a miss went from 31.0 to 25.2 ms, and broad searches were unchanged. On the access-key benchmark below, a member's miss through compiled policies went from 69.8 to 51.2 ms.
- **Access keys.** Their statements take 0.3–0.8 ms to plan. PostgreSQL switches to generic plans for the exact identifier and title tiers and for the verification, which then took 0.24–0.41 ms instead of 0.74–1.52 ms per statement on loopback, and keeps custom plans for prefixes, full text and fuzzy matching, which saves only the parse. With the [statement cache](#statement-cache), a member's miss took 13.0 ms instead of 15.5 ms at p50 and a full-text search 18.5 ms instead of 19.7 ms. At a network round trip of 0.5–1 ms, the additional round trips cost about as much as the generic plans save.

Keep client-side binding with access keys unless the database is on the same host or less than about 0.2 ms away, and measure over your network before switching. The SQL of a statement does not depend on the number of access keys, so users with different numbers of keys share prepared statements. psycopg keeps up to `prepared_max` (100 by default) prepared statements per connection; a search over many models and strategies can use more statement shapes than that. Behind PgBouncer in transaction pooling mode, prepared statements need PgBouncer 1.21 or later with `max_prepared_statements` set. With older poolers, keep the default client-side binding or set `"prepare_threshold": None`.

All settings:

| Setting | Default | Meaning |
| --- | --- | --- |
| `PGSNOOP_SEARCH_ALIAS` | `"default"` | Database alias for search and lookups. |
| `PGSNOOP_OPTIONS` | `{}` | Default `SearchOptions` values, see [Options](search.md#options). |
| `PGSNOOP_LOOKUP_TIMEOUT_MS` | `100` | Statement timeout of reference lookups, see [Lookup by reference](search.md#lookup-by-reference). |
| `PGSNOOP_ASYNC_POOL` | `{"max_size": 10, "max_idle": 300}` | Per-event-loop connection pool, see [Connection pools](async.md#connection-pools). `min_size` is ignored; other keys raise `ImproperlyConfigured`. |
| `PGSNOOP_ASYNC_MODE` | `"native"` | `"thread"` runs async search on Django's connection, see [Thread mode](async.md#thread-mode-for-tests). |
| `PGSNOOP_STATEMENT_CACHE_SIZE` | `512` | Compiled search statements kept per process, see [Statement cache](#statement-cache). `0` compiles every statement. |

## Statement cache

Search builds every tier statement from Django querysets. Building and compiling one costs 1–3 ms of Python time, often more than PostgreSQL needs to run it. Search therefore keeps the compiled SQL of tier statements in a least-recently-used cache per process and reuses it when a later search needs a statement of the same shape, such as the next keystroke of the same user or a search by another user whose permissions have the same structure. Each search binds its own values to the cached SQL: the search text, the IDs of results that earlier tiers returned, the allowed and required access keys, and the parameters of compiled policies and filters.

- **What decides reuse.** A cached statement is used only where compiling it again would produce the same SQL text and the same constant parameters. Its key contains the database alias, engine and binding mode; the SQL text of the compiled authorization predicate, which reflects the searched models, their policies or access keys, `filters=`, schema versions and outbox state, but not parameter values; the model priorities; the strategy with its configuration; the limits; how many results of which model earlier tiers excluded; and the SQL of the small-scope probe.
- **What is cached.** The tier statements of the built-in strategies, for indexes with and without access keys, including the short-prefix and small-scope probes. Custom strategies can opt in, see [Strategies](search.md#statement-cache).
- **What is not.** The authorization predicate is compiled for every search, because its SQL is part of the key, so policies and access keys are always read for the request. The verification of access-key results and hydration compile the live policy for every search. Strategies that do not opt in, such as `SemanticMatch`, whose embedding is converted before it becomes a parameter, are compiled every time, and so is a statement whose search text equals one of its constant parameters, for example a model label.
- **Memory.** An entry holds the statement and its key, including the authorization SQL: a few kilobytes, tens of kilobytes with large compiled policies.
- **Monitoring.** `SearchStats.statement_cache_hits` and `statement_cache_misses` count statements taken from the cache and statements compiled into it, see [Observability](observability.md).

On the access-key benchmark below, with a loopback PostgreSQL 19 server, the median per search over 30 repetitions changed as follows; the database work is the same, and the statements are byte-for-byte identical:

| Case | User | Python without cache | Python with cache | Total without cache | Total with cache |
| --- | --- | ---: | ---: | ---: | ---: |
| Miss, access keys | member | 12.4 ms | 4.1 ms | 19.7 ms | 10.6 ms |
| Miss, access keys | administrator | 10.9 ms | 2.8 ms | 17.3 ms | 8.6 ms |
| Full text, access keys | member | 12.4 ms | 5.4 ms | 21.7 ms | 14.1 ms |
| Two words, access keys | member | 13.7 ms | 6.1 ms | 30.6 ms | 22.3 ms |
| Fuzzy, access keys | member | 13.4 ms | 5.3 ms | 27.7 ms | 19.3 ms |
| Miss, compiled policies | member | 21.2 ms | 11.2 ms | 58.5 ms | 44.9 ms |

On the 120,000-document catalog benchmark, the p50 of a miss went from 28.0 to 19.1 ms, of a full-text match from 23.3 to 15.4 ms and of a typo from 28.0 to 18.2 ms. The remaining Python time of a search builds the policies and the authorization predicate, verifies access-key results and converts rows.

## Round trips

Search runs one statement per tier that it needs, so a search that reaches fuzzy matching runs about six statements in sequence, each a round trip. On loopback a round trip took 0.12 ms, so they cost under 1 ms per search; at 0.5–1 ms they cost 3–7 ms. Keep the search database close to the application servers. Sending several tiers in one message would save up to three round trips for the exact and prefix tiers, but it runs lower tiers before the earlier ones have filled the page and complicates the time budget; the [technical README](https://github.com/Tekpakma/django-pgsnoop/blob/main/TECHNICAL.md#round-trips) explains why search keeps one statement per tier.

## Background indexing

An [outbox worker](background-indexing.md) reads each leased batch with one query per model and publishes the rendered documents in groups of up to 100: per group one transaction, one statement per index that writes the documents and their keywords, and one that acknowledges the events. The cost per document is therefore mostly `render()` itself, building model instances and maintaining the document table's indexes, not round trips. Values that `render()` reads outside the `select_related()` paths of `dependencies`, such as reverse relations, still cost a query per object; declare forward paths as dependencies where you can.

`tests/benchmark_worker.py` on a loopback PostgreSQL 19 server on Windows, 3,000 virtual addresses, whose access key is three foreign keys away, and 3,000 articles with a Python renderer, at the default batch size of 100:

| Case | rc4 | rc5 |
| --- | ---: | ---: |
| Drain 6,000 inserted objects | 144/s | 1,840/s |
| Drain 3,000 objects after their group changed | 146/s | 1,717/s |
| `pgsnoop_rebuild`, documents unchanged | 148/s | 2,467/s |
| `pgsnoop_rebuild`, every document changed | 143/s | 2,261/s |

Documents per second. rc4 ran four statements and one transaction per document; rc5 ran 0.05 statements and 0.01 transactions per document. A batch size of 1,000 added 5–25%. On a copy of a production inventory, rc4 rendered 55–70 documents per second, and `pgsnoop_rebuild` of 46,000 documents took 634 s.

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
