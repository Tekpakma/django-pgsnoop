# django-pgsnoop technical README

django-pgsnoop gives a Django application one command-palette search across registered models, pages, and actions. PostgreSQL stores and searches model projections. Django policies determine which records each request may see. The React demo combines those results with recently opened items, favourites, and an optional AI action.

## Search request flow

```mermaid
sequenceDiagram
    actor User
    participant Palette as cmdk palette
    participant Django as Django endpoint
    participant Search as pgsnoop registry and engine
    participant PG as PostgreSQL

    User->>Palette: Open the empty search view
    opt Saved references exist
        Palette->>Django: Request favourite and recent previews
        Django->>Search: Resolve references with request scope
        Search->>PG: Fetch indexed rows allowed by live policies
        PG-->>Search: Return eligible rows
        Search-->>Django: Return preview candidates
        Django-->>Palette: Return authorized previews
    end

    User->>Palette: Type a query
    Palette->>Palette: Show matching public previews if available
    Palette->>Django: Send latest query after typing pause
    Django->>Search: Supply scope, selected models and limit
    loop Ranking tiers until the limit or budget is reached
        Search->>PG: Fetch eligible candidates with policy predicates
        PG-->>Search: Return ordered candidates
    end
    Search-->>Django: Return deduplicated model and provider hits
    Django-->>Palette: Replace suggestions with ordered server hits

    User->>Palette: Open a saved or provisional hit
    Palette->>Django: Recheck access by reference
    Django-->>Palette: Return current details or omit the result
```

| Component | Responsibility |
| --- | --- |
| [Registry and fields](pgsnoop/registry.py) | Discover app `search_indexes.py` registrations and define fields, dependencies, scope and providers. |
| [Index storage](pgsnoop/models.py) | Keep one `SearchDocument` per model label and object ID, with title, searchable text, weighted vector, metadata, schema version and revision. `SearchKeyword` holds individual identifiers and their boosts. |
| [Authorization](pgsnoop/authorization.py) | Compile request-scoped model querysets into document eligibility predicates. Combine them with model-specific filters and the expected index schema. |
| [Strategies and engine](pgsnoop/strategies.py) | Retrieve indexed candidates, score each tier, deduplicate results and stop when lower tiers cannot enter the requested limit. |
| [Search results](pgsnoop/types.py) | Return typed results for models and providers. Serialize explicitly through `as_dict()`. Model instance hydration is optional and batched. |
| [Demo](demo/frontend/src/playground.tsx) | Keep the palette responsive while Django searches, render server ranking in cmdk and open route hits through TanStack Router. |

The model tiers start with exact identifier (10), identifier prefix (20), exact title (30), and title prefix (40). Weighted full-text (50), optional final-word prefix (55), trigram fuzzy (60), and optional semantic (70) follow. Within a tier, score, model priority and stable identity break ties. Exact identifiers keep their priority even when a lower-tier match scores highly. Providers supply their own tier and ordered, authorized hits.

Title and identifier strategies use normalized indexed keys with PostgreSQL pattern operator classes. Full-text strategies use the GIN `tsvector` index, including final-word matching when enabled. Fuzzy search uses the `pg_trgm` word-similarity operator and GIN index to select candidates before scoring them. By default it requires four alphanumeric characters. The optional pgvector strategy uses an HNSW index, so approximate retrieval can reduce recall when permissions narrow the candidate set. [PostgreSQL trigram operators](https://www.postgresql.org/docs/15/pgtrgm.html)

The engine applies a configurable SQL budget, 100 ms by default, using transaction-local settings. `work_mem` and JIT overrides are optional. `search()` uses Django's database connection. `asearch()` uses pgsnoop's own per-event-loop connections on a search alias with the same live policy data. The response variants expose completion status alongside the ordered hits. `lookup()` and `alookup()` use the same eligibility predicates with an independent `PGSNOOP_LOOKUP_TIMEOUT_MS` statement timeout, also 100 ms by default. In async search, connection acquisition and provider work count against the search budget; a provider that fails or runs out of time is skipped and marks the response incomplete.

## Index writes and maintenance

```mermaid
flowchart LR
    A[Source or declared related table changes] --> B[PostgreSQL statement trigger]
    B -->|SQL projection| C[Update or delete documents and keywords]
    B -->|Python projection, root row| D[Upsert outbox event and advance revision]
    B -->|Python projection, related row| R[Append related key and path]
    C --> E[Source transaction commits]
    D --> E
    R --> E
    E --> F[SQL documents visible to eligible searches]
    E --> G[Pending Python documents omitted from search]
    E --> X[Worker expands related keys to root events in committed data]
    X --> G
    G --> H[Worker leases due events in one statement]
    H --> I[Render current source state without locks]
    I -->|Success| J[Publish and acknowledge if the revision is still current]
    I -->|Failure| K[Schedule retry]
    J -->|Replaced by a newer write| H
    K --> H
    J --> F
```

SQL triggers process changed rows through transition tables, so Django bulk updates and ordinary raw SQL writes follow the same path. PL/pgSQL keeps the plan each trigger statement gets on its first call in a session, usually for a single-row transition table, so update triggers compare old and new rows in a window per key rather than with a join, which a reused one-row plan would turn into a quadratic nested loop during a later bulk update. For declared forward relations, trigger-mode indexes refresh referencing documents inside the write. Their related-table writes use transaction-level advisory locking under `READ COMMITTED`, which protects projection correctness and serializes concurrent writes to all participating tables. A rollback undoes both source and index changes. Trigger-disabled imports and `TRUNCATE` require maintenance afterwards. [PostgreSQL transaction isolation](https://www.postgresql.org/docs/15/transaction-iso.html)

For Python projections, one pending event per model and object is captured in the source transaction. A worker never holds a lock on an event while rendering, so writes never wait for a render:

- **Lease.** One autocommitted `UPDATE ... WHERE id IN (SELECT ... FOR UPDATE SKIP LOCKED)` moves the due events' `available_at` 60 seconds ahead and returns their IDs and revisions. Other workers skip them; if the worker dies, they become due again when the lease ends.
- **Read and render.** After the lease, the worker reads the batch's objects with one query per model, `pk__in` over the batch's IDs through the base manager with `select_related()` on the index's `dependencies`, and renders each one outside any transaction that touches the outbox. An object the query does not return was deleted, and its document is removed.
- **Publish.** Rendered documents are published together, up to 100 or after at most a second of rendering, in one short transaction. One statement per index writes all its documents: it upserts or deletes each document and applies only the difference to its keywords, and skips documents whose event no longer has the rendered revision; it reads the events without locking them. The last statement before commit deletes each written event if it still has the rendered revision, locking it with `SKIP LOCKED`. If any written event changed revision or a writer holds it, the transaction rolls back and is repeated without those documents, so only documents whose events were acknowledged are committed. A writer's upsert therefore waits at most for this one statement and its commit, and a worker never waits for a writer.
- **Failures.** A document whose render fails is retried later without affecting the others. If writing the group fails, for example on one document's data or on a deadlock with another worker, nothing of it was committed, and each document is written again in a transaction of its own, so only the failing ones are retried later.
- **Supersede.** A write during the render bumps the revision and makes the event due at once, so the newer revision is rendered with the newer data, possibly by another worker at the same time. Rendering always reads objects after the lease statement, so a write the render did not see has a newer revision. Event IDs are never reused, and only the revision that is still current is published, so an older render cannot overwrite a newer one. If a writer still holds the row when the worker retries once at the end of its batch and that write then rolls back, the event waits for its lease.

Failed events back off up to an hour. Until the event clears, search and by-reference lookup omit the dirty document. Keep renderers local and side-effect-free. Every enqueue sends a `pgsnoop_outbox` notification that PostgreSQL delivers at commit, once per transaction, so a listening worker starts within milliseconds instead of a poll interval. `pgsnoop.notify = off` skips it, see [Operations](docs/operations.md#workers-and-maintenance).

On a loopback PostgreSQL 19 server, a worker rendered a batch of 100 events at 5 ms each. Previously it held row locks on the whole batch, and an update to the last object in the batch waited 1,038–1,075 ms. With leases the same update took 1.6–6.6 ms.

Until rc4, the worker read each object with its own query and published each document in its own transaction of about five statements, about seven round trips per document. On a copy of a production inventory it rendered 55–70 documents per second, and `pgsnoop_rebuild` of 46,000 documents took 634 s. Reading a batch with one query per model and publishing documents in groups needs about 0.05 statements per document; `tests/benchmark_worker.py` measures it, see [Performance](docs/performance.md#background-indexing).

### Deferred fan-out without locks

Outbox triggers on a related table do not join to roots. An update that changes a related row (compared by its projected columns when the index keeps the default `render()` on concrete columns, or by its whole-row text otherwise) or a delete appends `(index, path, key)` to `pgsnoop_relatedevent`, where the path ends at that table and the key is the value of the column the path's foreign key references. Root update triggers apply the same column guard when the default `render()` reads only concrete columns. The table has no unique constraint, so concurrent writers never wait on each other's queue rows or on a worker. Before rendering, `process_batch()` runs one statement per index and path:

```sql
WITH claimed AS (
    DELETE FROM pgsnoop_relatedevent WHERE id IN (
        SELECT id FROM pgsnoop_relatedevent WHERE content_type = ... AND relation = ...
        ORDER BY id LIMIT 1000 FOR UPDATE SKIP LOCKED)
    RETURNING object_id
), queued AS (
    INSERT INTO pgsnoop_outboxevent ...
    SELECT DISTINCT root.id::text FROM root_table root JOIN hop_1 ... 
    WHERE hop_n.fk IN (SELECT object_id::key_type FROM claimed)
    ON CONFLICT (content_type, object_id) DO UPDATE SET revision = revision + 1, ...
    RETURNING 1
)
SELECT (SELECT count(*) FROM claimed), (SELECT count(*) FROM queued);
```

The global lock in trigger mode prevents this interleaving: transaction A inserts a root that references P and has not committed, transaction B updates P and commits, then A commits. In trigger mode B's join cannot see A's root, so without the lock A's document would keep P's old value. In outbox mode the document converges without a lock:

1. **Each write queues its own event, visible only after it commits.** A root insert, update or delete queues the root. A change to a row on a path, including its foreign key to the next hop, queues the row's key for that path, and so does its deletion. Inserting a related row queues nothing: a root reaches a row only through a foreign key on the path, writing that foreign key queues an event, and foreign key constraints, checked at commit, keep committed rows from referencing missing ones. A key deleted and inserted again in one transaction, which deferred constraints allow, is covered by the delete's event.
2. **Expansion reads the commit that queued the event.** All parts of the expansion statement share one snapshot. A claimed event is in that snapshot, so the transaction that queued it committed before it, and the joins see that transaction's changes together with every root and hop committed by then.
3. **Rendering reads at least that much.** The expansion commits the root events; the worker leases them in a later statement and renders after that, and under READ COMMITTED each statement reads a newer snapshot. A write during a render bumps the revision, so that render is discarded and the root is rendered again; only the current revision is published, so the last published render reads the newest committed state.

Let T be the last committed transaction that changed root r or a row on r's paths, including a foreign key. After T commits, r's paths and the rows on them no longer change. If T changed r itself, r's event is rendered after T. If T changed a related row x, the expansion of x's event runs after T, finds r through the final paths, and queues r. Either way the last render of r reads the final state. In the interleaving above, B's event is expanded after B commits: if A has committed by then, the expansion finds A's root; if not, A's own root event is rendered after A commits, which is after B. Repointing an intermediate foreign key changes that hop's row and queues its key, and the expansion follows the new path. A root's own foreign key is a root change. A key that changes together with its references queues both old and new keys. Writers can use any isolation level, since only the worker reads across tables.

The cost is lag. A related change keeps the previous document visible until the worker expands it; afterwards the document is hidden until republished. Authorization is evaluated on live data at query time, so the lag never shows an object to a user who may not see it. On a loopback PostgreSQL 19 server with 10,000 roots per related row, a trigger-mode rename took 822 ms and the global lock; the same fan-out through the rc1 outbox took 127 ms and the lock; the deferred outbox took 2.0 ms and no lock. The worker expanded the change into 10,000 root events in 219 ms and, before rc5 read and published documents in batches, rendered them in 49 s. A second writer to the related table waited 1,039 ms behind a transaction that held its related write open for a second in trigger mode, and 2 ms in outbox mode.

Generated trigger migrations freeze the SQL and declare table dependencies. Generate and review them alongside changes to registrations, then apply them through `migrate` for both a fresh installation and an upgrade. Run the same migration check in CI. Keep PostgreSQL's search path consistent and limited to trusted schemas.

| Command | Use |
| --- | --- |
| `pgsnoop_makemigrations --check` | Verify trigger migration coverage in CI. |
| `check --deploy --database default` | Inspect deployed trigger and extension configuration. |
| `pgsnoop_worker` | Drain due Python indexing events in bounded batches, or keep running with `--listen` and wake up on commit notifications. |
| `pgsnoop_inspect --json` | Report projection versions, pending and due counts, retries, next attempt, and oldest pending age in seconds per model. |
| `pgsnoop_reconcile` | Repair missing, obsolete and orphaned projections. Use `--full` to refresh existing same-version rows too. |
| `pgsnoop_rebuild app.Model` | Regenerate a selected index after a projection change or import. |

`oldest_pending_age_seconds` measures time since a document first joined the current backlog. Retries and new revisions preserve that timestamp. After the worker catches up, the age returns to `null`. The migration initializes the age of an already-pending row at the time of the upgrade. Alert on queue age when delayed indexing affects the application, and use `pgsnoop_worker` to drain work after a worker outage. A PostgreSQL integration test rebuilds while a source update commits and verifies the current projection is published with the live policy still in effect.

## Client previews, routes and AI

The demo stores references in browser storage, per demo persona. Entering the empty search view loads one authorized batch of up to 50 favourites and 128 recent references. The palette also refreshes on scope changes and on return to a backgrounded tab. It shows up to ten recents. While typing, the palette can show public help from memory and waits for the current response to show restricted result titles. This keeps private titles out of provisional results and makes their time to display depend on the network.

Catalog search uses a 125 ms trailing delay, one in-flight request and one latest queued edit. Pasting, selecting an example or changing the scope skips the delay. The palette drops stale responses and clears previews on an explicit scope change. Opening a saved or provisional hit looks it up again under the current scope before showing details or navigating. Finished catalog results can be opened from their returned data. Each destination is responsible for access checks for its own data and actions.

The demo recognizes four-digit `CP-` and `CO-` identifiers and the optional letter suffix on a `CP-` identifier. An unfinished identifier searches authorized keyword prefixes. A complete identifier that resolves to one authorized exact match can finish after the exact tier. A missing or ambiguous exact match continues through the regular tiers. Generated identifiers with variable-length numbers still use regular progressive ranking. Name searches combine the lexical and text tiers and use fuzzy matching if those tiers return no authorized model hit.

A local comparison on 150,012 documents called the Django search view 40 times per case and strategy. For Operations, `CP-1234` went from six database round trips to one and from 12.0 ms to 3.2 ms p95. `CP-12` also went from six round trips to one and from 29.8 ms to 3.3 ms p95. The prefix returned two results in both runs. The new path completed every sample. These timings exclude HTTP transport and the browser typing pause.

Pages use the typed provider interface and share the result list with model hits. Route registration and navigation stay in the application. In the demo, **Ask AI** makes a separate request after selection. With Workers AI configured, that request can send the question and up to five authorized excerpts to Cloudflare using credentials held server-side. The HTTP client rejects redirects and limits response size. The host application owns consent, data-egress rules, provider timeouts and quotas. [Workers AI API](https://developers.cloudflare.com/workers-ai/configuration/open-ai-compatibility/)

## Security boundaries

The model index contains denormalized private data. Give its database access and backups the same protection as the source tables. Start with a trusted authenticated user and tenant in `SearchContext`. A missing `scope_queryset()` defaults to no rows. A policy grants visibility to the whole serialized result, so index only fields that its recipients can see. Provider implementations enforce their own result access. Resolve personalized results with live policy data on the primary or an alias that gives equivalent visibility.

- **Policy membership preserves queryset shape.** Search and lookup use a correlated `EXISTS` for plain row filters, including filters on scalar annotations such as `annotate(shared=Exists(...))`. For a window filter, slice, grouping, set operation, or a selected expression that could return a set, they take the primary key from the original row set in a derived table. Policies with a set-sensitive projection must select the model's primary key. Unsupported projections fail closed. [PostgreSQL window evaluation](https://www.postgresql.org/docs/15/tutorial-window.html)
- **Access keys never grant visibility.** For an index that declares `AccessKey` fields, the tier statements filter on the document's stored keys (`access_keys && allowed`, `@> required`) instead of the compiled policy. The keys only preselect candidates: before a response is built, one statement checks the page's keyed results and up to five spare rows per tier against the live `scope_queryset()` by primary key, and drops every denied result. `SearchPlan.response()` withholds keyed results until that verification has run, so a cancellation, timeout or error before it returns none of them; a verification that cannot finish within its own 20 ms after the budget drops them too. Stale keys, for example an outbox document whose related row moved to another group and was not rendered again, can therefore hide an object until the next render, but cannot show one the live policy denies. A full page shortened by more denials than spares is reported as incomplete. Lookups and hydration keep reading the live policy directly.
- **Latency is not authorization-blind.** PostgreSQL reads index entries before the policy filters them, so the time of a search grows with matches the user cannot see. On the 120,000-document benchmark, the identifier prefix `cp` took 475 ms for a user who sees no records and `zz` took 3 ms. The short identifier-prefix probe reads up to `limit` keyword boosts without authorization to choose between query plans. It returns no data to the caller. Authorizing it measured 2.7–4.5 ms instead of 0.3–0.7 ms for a typical user and up to 244 ms when nothing was visible, while the authorized queries that follow show the same difference. The bounded word-prefix scan similarly takes a window of the first object IDs per model before authorizing rows. Rate-limit search or pad response times if record existence must not be inferable from timing.
- **Revocation is checked at the next request.** The palette revalidates shortcuts before redisplay or opening and reuses only the public help entry across queries. A response already visible in a tab reflects the permissions at the time it was fetched. Bind stored references to the authenticated account and tenant in a host application, and clear them on logout or scope change.
- **The demo is local and synthetic.** The launcher binds to loopback, and the application rejects non-loopback clients and unexpected hosts. Debug pages are disabled. The demo limits request body size, protects POST requests with CSRF, and sends personalized responses with no-cache headers. The persona selector simulates identities. Use session-derived identity and apply the Django deployment checklist when integrating into a host application. [Django deployment checklist](https://docs.djangoproject.com/en/5.2/howto/deployment/checklist/)

## Performance and release verification

Benchmark the authorization predicates and queries the application will actually use. Include exact identifiers, sparse and broad prefixes, short final-word prefixes, typos, and queries with no authorized matches. Capture `EXPLAIN (ANALYZE, BUFFERS)` for individual tiers and measure end-to-end p95 under concurrent typists. The 100 ms target is a workload objective. Track request count per typing session, cancellation, deadline exhaustion and relevance alongside latency. [Repository benchmark commands](docs/testing.md#benchmark)

In a loopback run against the Django demo on PostgreSQL 15.2, the catalog had 150,012 indexed documents. The client measured HTTP p95 for 50 warm requests per case and concurrency level under the Operations persona. The figures include the local server and JSON overhead. Browser delay, production network latency and deployment capacity require separate measurements.

| Search case | One client | Eight concurrent clients |
| --- | ---: | ---: |
| `CP-1234` identifier | 20 ms | 74 ms |
| `os` city prefix | 18 ms | 74 ms |
| `nordwnd` typo | 35 ms | 102 ms |
| `intermodal freight` broad text | 44 ms | 109 ms |
| `zqxv system xyzq` miss | 21 ms | 87 ms |

One of the 50 broad-text requests at eight-client concurrency returned `budget_exhausted`. The other cases completed in every sample.

In a separate loopback preview test, a batch of 128 references took 9.82 ms at p95 and returned about 33 kB of JSON. A 178-reference batch took 10.52 ms at p95 and returned about 45 kB. That test used 25 sequential samples per size. Measure payload and connection overhead on a real network before expanding the warm set.

The demo search endpoint reports `complete`, `prefix`, or `budget_exhausted`. The palette distinguishes an empty completed search from a timeout and labels partial results. A cancelled reference lookup returns a retryable HTTP 503. The 1.5-second browser timeout covers the shortcut HTTP request separately from its database timeout.

GitLab runs a PostgreSQL test matrix, a Wagtail wheel consumer job, and Django demo and Chromium tests. The browser tests exercise permission revocation against the seeded database, delayed replies after a persona switch, and timeout messaging. The demo's test job is required for publishing. [Playwright GitLab CI documentation](https://playwright.dev/docs/ci#gitlab-ci)

The scheduled load jobs retain results independently of the publish pipeline. The Wagtail job enforces p95 below 100 ms, an incomplete rate below 1%, and zero uncaught PostgreSQL timeouts across its workloads. Database work comes from top-level `pg_stat_statements` counter deltas. The mixed workload includes the writer's work, and the per-search figures divide by completed searches. Statement execution time measures elapsed time inside PostgreSQL. Use host CPU metrics if you need to isolate CPU time. For application monitoring, count `SearchResponse.complete=False` alongside latency and count lookup timeouts independently; the `search_completed` signal and the OpenTelemetry spans report latency and completion per search ([Observability](docs/observability.md)). [Release benchmark commands](docs/testing.md#release-benchmarks)

The Chromium load job measures the display of current server results after actual typing. A local run on 150,000 generated records measured 185.8 ms p95 over 50 hit queries, including the 125 ms typing pause. All 60 typing bursts sent one search request each, and every response completed.

The command-palette relevance run found a judged result in the top three for 56 of 58 positive queries and produced no matches for all seven negative cases. At eight clients it reached 70.0 ms p95, with 120 of 2,760 searches marked incomplete. Those incomplete results came from three queries. The captured plans show expensive supplemental fuzzy matching for two queries and a broad text search under a policy that allowed only two documents.

A later replay using fuzzy matching only as a fallback reached 67.3 ms p95 and marked 43 of 2,760 searches incomplete. The broad search under the two-document policy accounted for 40 of those incomplete responses. The judged top-three result held at 56 of 58 and recall@10 fell from 92.2% to 91.4% after one relevant alternative was omitted.

### Progressive execution

Search runs tiers in rank order and stops as soon as authorized hits fill the requested page. Exact identifiers can fill the page in one search query. Running the tiers progressively lets the engine skip lower-priority SQL and retain completed results when a later tier exceeds its budget.

On the 150,012-document demo with PostgreSQL 15.2, an experiment that combined lexical tiers in one SQL statement saved one or two round trips for six of seven warmed cases. At eight clients, mixed Python API p95 was 93.8 ms with progressive execution and 94.0 ms with the experiment, across 1,120 searches per path. Chromium p95 from the last keystroke to the first fresh result was 189.4 ms and 190.8 ms respectively, across 40 hit queries per path, including the 125 ms typing pause. Every typing burst sent one search request. The round-trip reduction yielded no observed latency gain on the loopback workload, so the library uses one progressive execution path.

### Ranking a small authorized scope

For unresolved multiword queries across multiple models with a final word of at least five characters, a bounded source lookup can reduce text and fuzzy work. A materialized query reads up to 129 rows from the live policy querysets. At 128 rows or fewer, PostgreSQL deduplicates the keys and fetches their documents through the compound unique index. Above the cap, PostgreSQL ranks through the existing indexed path and later tiers skip the probe for that request. Counting rows before deduplication lets duplicate-producing joins reach the fallback early. Set-sensitive, distinct, and locking policies use the indexed path.

Both branches apply the same document predicate, including model filters, schema version, and pending outbox work. The probe and ranking share the statement snapshot and timeout. A later tier that uses a small-scope probe reads the live policy again. [PostgreSQL CTE materialization](https://www.postgresql.org/docs/15/queries-with.html#QUERIES-WITH-CTE-MATERIALIZATION)

A read-only PostgreSQL 15.2 replay interleaved both paths on 150,031 documents with eight clients and 128 samples per case and path. The broad miss for a user with two visible records fell from 113.9 ms to 76.3 ms p95. All 128 baseline requests for that case were incomplete, and all 128 finished with the bounded lookup. The ordinary broad query went from 106.9 ms to 89.3 ms p95, and the ordinary miss rose from 52.5 ms to 55.2 ms. The two paths returned the same ordered results for all six relaxed-budget reference cases. `EXPLAIN (ANALYZE, BUFFERS)` showed two document key lookups and zero executions of the global GIN scan on the small-scope branch.

### Access keys

When many models reach their owner through several joins, embedding every compiled policy in every tier statement makes planning and Python compilation, not execution, the cost of a search. Trigger SQL and outbox workers store each document's declared keys, such as `group:12`, sorted and deduplicated in a `text[]` column with a GIN index; a trigger index refreshes them in the writing transaction when a declared related row changes or is repointed. Text keeps one column usable for several namespaces and for integer, UUID and character sources; an integer array would be smaller but could not namespace. Keyed models with the same allowed keys share one branch of the document predicate, `content_type IN (...) AND schema_version = ... AND access_keys && ...`, so the predicate stays short however many models use it. Search over-fetches five rows per tier and verifies the page, see the security boundaries above. On the 71,500-document benchmark in `tests/benchmark_access.py`, a member's full-text search went from 4.8 ms of planning per statement and 123.7 ms in total, mostly incomplete, to 0.5 ms and 29.9 ms; compiling the six policies took 10.2 ms in Python and the keys 1.8 ms. [Performance](docs/performance.md#policies-that-join-many-tables) lists all cases and the plan change for unrestricted users.

The allowed and required keys are each sent as one `text[]` parameter, `access_keys && %s::text[]`, rather than as an `ARRAY[...]` with one parameter per key. The SQL is then the same for every number of keys, so the statement cache and PostgreSQL's prepared statements serve all users whose keys have the same structure.

### Statement cache

With access keys, compiling the tier statements became the largest cost of a search: on the access-key benchmark, building and compiling them took 8–9 ms of a member's 12–14 ms of Python time, more than PostgreSQL needed to run them. `pgsnoop/statement_cache.py` keeps compiled statements per process in a thread-safe LRU mapping (`PGSNOOP_STATEMENT_CACHE_SIZE`, 512 entries by default, 0 disables it) and the plan binds each request's values to them. The same plan code serves synchronous and async searches, so both use the cache.

**Markers.** `SearchPlan` builds every statement from a view of its state, through the same code, either with the request's values or with markers in their place. There are two kinds of marker:

- `SlotText`, a `str` subclass, for the search text and for the object IDs of earlier results that later tiers exclude. Strategies see the real text, so they decide as they would with the plain string. Django passes a string from a lookup, `Value`, `SearchQuery` or trigram function to the parameter list without converting it, so the parameter is the marker object itself.
- `Slot`, for each parameter of the compiled filters: the authorization predicate, the per-model predicates of the highest-boost identifier prefix, and the policy SQL of the small-scope probe. These are compiled once per search, as before, and inserted into statements as SQL text with their parameters, so the statement around them never looks at the values.

On a miss the statement is compiled with markers; every parameter is then either a marker, whose position and slot name are recorded, or a constant. The cache keeps the SQL, the constants, the positions and the row decoder, which keeps the column converters but not the query and passes computed columns, such as the score, a stand-in with their output field, so a cached entry keeps no values of the request that compiled it; a test walks every entry to check this. Every search, including the one that compiled the entry, gets its statement by putting its own values into the recorded positions.

**Key.** The key is the database alias, its engine and binding mode; the SQL text and parameter count of the compiled authorization predicate; the label and priority of each model in scope; the strategy object, which for the built-in frozen dataclasses includes their configuration, and the strategy methods the statement calls, so a patched method gets its own entries; the site in the plan, such as the ranked tier, the short-prefix probe, the keyword sample or the highest-boost union; the limits, which Django writes into the SQL; whether earlier tiers have excluded results (excluded `(content_type, object_id)` pairs are sent as two `text[]` parameters via `unnest`, so one cached entry serves any count or mix of models); and the SQL text of the per-model predicates and of the small-scope probe with its row cap.

**Why the bound statement is the freshly compiled one.** Let request A compile statement S under key K, and let request B have the same key.

1. *SQL text.* Django compiles an expression tree deterministically. The tree is determined by the site, the strategy class, configuration and methods, the limits, the models and priorities, whether earlier tiers have excluded results (excluded pairs are bound as two `text[]` parameters), and the SQL text of the compiled filters, all part of K. Request values enter the tree only as markers, which change parameters, not SQL. The built-in strategies decide only whether they apply from the text, such as a minimum length or an alphabetic final word, which decides whether a statement is built at all. The engine's own decisions on the text, such as a short prefix, the length of the final word or the number of words, choose which statement is built, that is its site.
2. *Constants.* A request value reaches a statement only as a marker or inside a compiled filter. The built-in strategies pass the text unchanged and derive no strings from it, so every other parameter is the same for every request with key K. As a safeguard, a constant equal to the search text would be a copy the markers did not follow, and that search compiles the statement without caching it; this also covers a text that happens to equal a constant, such as a model label.
3. *Slot values.* B's value for each slot comes from B's own text, IDs and compiled filters, numbered in the same order. B's compiled filters have the same SQL text as A's, part of K, and therefore the same parameters in the same order.
4. *Types.* The bound values are the objects a fresh compilation would pass: the text, the IDs as read from the rows, and the filter parameters as Django already adapted them, such as `Int4`.

**Custom strategies.** Their SQL may depend on the text in ways the engine cannot see, so they are compiled every time unless they define `statement_cache_key(query)`. Their statements are not cached when a constant parameter or the SQL contains the search text, which catches patterns such as `icontains`, or when their SQL embeds the `documents` queryset, which is compiled with a marker that rejects caching. Other derived values cannot be detected, which the documentation states as the condition for opting in. `SemanticMatch` does not opt in: pgvector converts the embedding before it becomes a parameter.

**Not cached.** The authorization predicate is compiled for every search: its SQL is part of the key, and policies and keys must be read for the request. The verification of access-key results and hydration compile the live policy for every search. Settings statements are plain strings.

**Verification.** The test settings set `PGSNOOP_STATEMENT_CACHE_VERIFY`, so every statement the suite takes from the cache, in every test, is compiled again with the request's values and compared by SQL, parameter values and parameter types; a difference raises `AssertionError`. `tests/test_statement_cache.py` runs about 950 search configurations, each once without and twice with the cache, and compares every statement and the responses: all built-in strategies and option combinations, single and multiple words, short and long prefixes, identifiers, typos and the whole-word fallback, misses, unicode and punctuation, compiled policies, access keys and both in one search, required keys, administrators and users without visible models, `filters=` on models with and without keys, limits from 1 to 20, hydration, the small-scope probe and its fallback, 120 randomized searches, native async search and threads sharing the cache. Removing the limits, the exclusion shape, the authorization SQL or the priorities from the key made these tests fail; compiling excluded IDs as constants was caught by the copy safeguard, which left those statements uncached.

On the access-key benchmark the cache reduced a member's Python time per search from 12.4 to 4.1 ms for a miss and from 12.4 to 5.4 ms for full text, see [Performance](docs/performance.md#statement-cache).

### Round trips

Search runs one statement per tier that it needs and stops when the page is full. Outside transactions each statement carries its settings, so each costs one round trip: on the access-key benchmark a selective identifier prefix ran 3 statements, full text and misses 6, and searches with fuzzy matching or verification 7. A `SELECT 1` round trip on loopback took 0.12 ms at p50, under 1 ms per search; at 0.5 and 1 ms the same statements would cost 3–3.5 and 6–7 ms.

Fewer round trips would require sending tiers before the earlier ones have returned:

- **Several statements in one message.** Later tiers could not exclude the earlier tiers' results in SQL; they would have to fetch up to a page more and deduplicate in Python. When an early tier fills the page, the later statements are wasted work, and the fuzzy and broad full-text tiers cost 3–70 ms on the benchmarks. An error or cancellation aborts the rest of the message, and psycopg then reports only the error, so a timeout in a late tier would lose the results of the earlier tiers in the same message and turn a partial response into an empty one. PostgreSQL applies `statement_timeout` to each statement of a message separately, so a message of k statements could run k times the remaining budget unless `transaction_timeout`, available from PostgreSQL 17, caps it.
- **One statement combining tiers** with `UNION ALL` or `LATERAL`. The earlier experiment above found no gain on loopback, and a timeout loses every tier of the statement.
- **Only the exact and prefix tiers.** These are index lookups of 0.7–1.3 ms each on loopback. Combining them saves up to three round trips for searches that reach full text: 0.4 ms on loopback, 1.5 ms at 0.5 ms and 3 ms at 1 ms per search, against 13–30 ms per search with the statement cache. Searches whose exact identifier fills the page would run three more statements.

Search therefore keeps one statement per tier, with exact early stopping, a partial response on timeout and a budget that holds per statement. The saving matters only where a round trip takes 0.5 ms or more, and there a closer database helps every statement. With server-side binding, a search runs in a transaction whose start, settings and commit add three to four round trips, see [Performance](docs/performance.md#settings).

### Wagtail search workload

The opt-in downstream benchmark uses the packaged wheel and the pinned wagtail.org application. It creates a synthetic page tree with drafts and private sections. Every returned ID is checked against Wagtail's `Page.objects.live().public()` queryset. The run exercises permission revocation before load and verifies that the final published revision is visible through `search.lookup()`. [Wagtail benchmark setup](docs/testing.md#simulate-a-larger-wagtail-site)

A local run on Wagtail 8.1 and PostgreSQL 15.2 indexed 150,161 documents, of which 113,813 were public, across a tree with 31 private sections. Latency is measured at the synchronous Python API with a 100 ms search budget and warmed database connections.

| Workload | Searches | p95 | p99 | Incomplete | Top three on labeled requests |
| --- | ---: | ---: | ---: | ---: | ---: |
| One client | 192 | 65 ms | 67 ms | 13 | 120 / 132 |
| Eight clients | 1,536 | 124 ms | 172 ms | 149 | 934 / 1,056 |
| Eight clients and 24 editorial publishes | 1,536 | 134 ms | 177 ms | 212 | 912 / 1,056 |

Both exact identifiers ranked first in the reference run. Ten of eleven labeled queries found their intended page in the top three. The typo `vandouver` missed Vancouver even with a relaxed budget. Under concurrent publishing, final-word prefix searches had the highest incomplete count among query categories. One plan also showed a 30 ms object-order index walk for the final-word prefix stage of `northbrdge`, before trigram matching found the intended page.

The initial run encountered a PostgreSQL timeout that reached the caller during Wagtail's restriction query. The harness counts these separately from incomplete responses. The complete run recorded zero escaping timeouts. Both runs checked returned rows against Wagtail's visibility rules.

After the fixes, the same workload produced the following results. Dense final-word prefixes use a bounded probe in result order, and sparse matches use the GIN candidate path. A short final word with an authorized completion now skips fuzzy supplementation. The previous plan for that fuzzy pass on `terminal osl` took 75 ms on its own. Single long words also use PostgreSQL's indexed whole-word trigram match, which recovered Vancouver at rank one for `vandouver`. [PostgreSQL trigram index support](https://www.postgresql.org/docs/15/pgtrgm.html#PGTRGM-INDEX)

| Workload after fixes | Searches | p95 | p99 | Incomplete | Top three on labeled requests |
| --- | ---: | ---: | ---: | ---: | ---: |
| One client | 192 | 31 ms | 34 ms | 0 | 132 / 132 |
| Eight clients | 1,536 | 101 ms | 135 ms | 27 | 1,047 / 1,056 |
| Eight clients and 21 editorial publishes | 1,536 | 106 ms | 143 ms | 24 | 1,048 / 1,056 |

Final-word prefix incomplete responses during publishing fell from 128 to seven. All eleven labeled queries hit the top three in the relaxed-budget reference. The mixed workload still exceeded 100 ms p95. PostgreSQL cancellation during permission-query setup now yields an incomplete search response or a `LookupTimeout`. Savepoints protect existing Django transactions when the policy uses their connection.

A later release-gate run on a disposable PostgreSQL 15.2 server over loopback TCP retained its report after missing both eight-client objectives. The read-only run reached 112.0 ms p95 with 36 of 1,536 incomplete searches. With 21 publishes, it reached 108.1 ms p95 with 31 incomplete searches. The mixed run completed 101.7 searches per second and recorded 3.83 ms of top-level statement execution time per completed search, including publishing work. All returned IDs passed Wagtail's public policy and no PostgreSQL timeouts reached the caller.

### PostgreSQL session tuning

The captured Wagtail plans showed in-memory sorts, zero temporary writes, and shared-buffer hits. Broad text used a parallel scan, and some selective prefix plans launched a worker for a small candidate set. The loopback cmdk corpus was tested with zero, one, and two allowed parallel workers per query. At eight clients and 800 requests per setting, the three configurations measured 69.56, 70.13, and 70.93 ms p95 respectively. This run supports keeping PostgreSQL's default for the current workload. [PostgreSQL resource settings](https://www.postgresql.org/docs/15/runtime-config-resource.html)

The same test exposed a typo regression on `nordwnd`. Combining both trigram predicates made PostgreSQL recheck over 12,000 candidates. Running the whole-word matcher only after ordinary search returns no authorized model hit restored all four results within budget in the follow-up. The change leaves both trigram operators on the existing GIN index.
