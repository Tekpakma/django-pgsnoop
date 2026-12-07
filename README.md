# django-pgsnoop

Unified search for Django models, pages, and actions using PostgreSQL. Search applies live Django queryset permissions before ranking and limiting results. Index updates run in the source transaction or are captured in a PostgreSQL outbox for Python processing.

[Technical README](TECHNICAL.md) covers the request flow, indexing, security boundaries, and performance verification.

## Try the command palette

Run the local React demo from this checkout. It requires Node.js 20.19+ or 22.12+, `uv`, and PostgreSQL 14+ server tools on your PATH.

```sh
./demo/run.sh
```

Open `http://127.0.0.1:8765/` and press Cmd+K or Ctrl+K to focus search. Try `intermodal freight` for a broad search, `CP-1234` for identifier ranking, `nordwnd` with fuzzy matching on and off, and `quarterly` as Operations and Finance. The palette uses the server’s result order and lets you inspect each hit’s match tier and score. [cmdk filtering options](https://github.com/dip/cmdk#command-cmdk-root)

The palette sends one search after 125 ms of typing inactivity. Pasting a query, selecting an example, or changing the search scope bypasses that delay. Each palette allows one search request in flight and keeps only the newest queued edit. Django checks access for each search and stops when the higher-ranked matches fill the list.

While a query is pending, the palette can match the public Search help entry in memory. Titles from private records and restricted pages appear after the current server response. Changing persona or source clears the in-memory results immediately.

Try `os` or `vanc` to find records containing Oslo or Vancouver. The palette uses `FullTextPrefixMatch` after ordinary full-text matches, so a partially typed city can match inside a title or description.

The launcher builds the frontend, migrates and seeds a temporary PostgreSQL database, and starts Django on loopback. By default it generates 150,000 records across customers, contracts, and articles in addition to the curated examples. The generated data includes separate ownership, shared access, and common search terms that repeat across records. Press Ctrl+C to stop the server and discard its sample data. Set `PGSNOOP_DEMO_PORT` to choose another web port. The user selector is for synthetic demo data. Set `PGSNOOP_DEMO_ROWS` to change the generated corpus size.

```sh
PGSNOOP_DEMO_ROWS=300000 ./demo/run.sh
```

### Favourites

Highlight a record or page and choose **Favourite**. Clear the query to see saved items. The demo stores up to 50 references per persona in the current browser. Django resolves saved records through `search.lookup()` and checks page access each time the list loads, so the palette shows current titles and omits inaccessible items. Favourites appear in the empty-query view and regular matches keep their server ranking.

### Recently opened

Open or inspect a result to add it to **Recently opened**. The browser saves up to 128 references per persona and shows up to ten recents before you type. One authorized lookup loads favourites and recents each time the empty search view opens or is refreshed. During typing, the palette waits for the server before displaying private titles. When PostgreSQL responds, the palette shows its ordered results and labels recent items.

Opening a shortcut cancels any queued catalog search. Django rechecks access by reference before the palette shows record details or navigates to a page. An item that is no longer available is removed from the current suggestions.

### Navigation and Ask AI

Search for `search help` or switch to Operations and search for `manifest`. Selecting either page in the cmdk list opens its TanStack Router destination. Django supplies the route suggestions through the existing search provider and checks access again when the manifest loads. [TanStack code-based routing](https://tanstack.com/router/latest/docs/routing/code-based-routing)

Select **Ask AI** at the bottom of the same list to see an answer and its search context. The default demo builds a local answer from the matching records. To use Cloudflare Workers AI, set `PGSNOOP_DEMO_CF_ACCOUNT_ID`, `PGSNOOP_DEMO_CF_API_TOKEN`, and `PGSNOOP_DEMO_CF_MODEL` in the server environment before running `./demo/run.sh`. The separate AI request sends the question and up to five authorized sample excerpts after selection. [Cloudflare Workers AI API](https://developers.cloudflare.com/workers-ai/configuration/open-ai-compatibility/)

## Quick start

Requires Python 3.11+, Django 5.2 to 6.1, PostgreSQL 14+ (15+ with Django 6) with a UTF-8 database encoding, and psycopg 3. Install `django-pgsnoop`, with extras such as `django-pgsnoop[async,strawberry]`, from your package index, or `pip install .` from this checkout. Add `"django.contrib.postgres"` and `"pgsnoop"` to `INSTALLED_APPS`.

Create a `search_indexes.py` module in your Django app. pgsnoop discovers these modules at startup.

```python
from pgsnoop import KeywordField, SearchIndex, StoredField, TextField, search

from .models import Customer
from .policies import CustomerAccessPolicy


@search.register(Customer)
class CustomerSearch(SearchIndex[Customer]):
    dependencies = ("country__region",)
    url_pattern = "/customers/{object_id}"

    title = TextField("name", boost=5)
    business_id = KeywordField("business_id", boost=10)
    description = TextField("description")
    country = TextField("country__name")
    region = StoredField("country__region__name")

    def scope_queryset(self, queryset, context):
        if context.request is None:
            return queryset.none()
        return CustomerAccessPolicy.scope_queryset(context.request, queryset)
```

Generate the synchronization migrations, review them, and apply them.

```sh
python manage.py pgsnoop_makemigrations
python manage.py migrate
python manage.py pgsnoop_rebuild customers.Customer
```

`pgsnoop_makemigrations` writes one migration per app with frozen, reversible trigger SQL and dependencies on every table that SQL reads. Run it again after changing an index: it removes the previous frozen SQL and installs the new version, and it removes the triggers of unregistered indexes. Use `--check` in CI. `check --deploy` reports missing trigger migrations (`pgsnoop.E005`) and, with `--database`, missing, disabled, or out-of-date triggers in the database and a database encoding other than UTF-8. `pgsnoop_sql app.Model` prints the SQL for review. The command renders PostgreSQL column types without connecting, so it also works with SQLite settings.

pgsnoop’s own migrations and the generated trigger migrations run only on PostgreSQL. On other databases they record the model state and create nothing, so a project can keep a SQLite test configuration. Search itself requires PostgreSQL.

Text, character, integer, UUID, boolean, decimal, and `GenericIPAddressField` columns can be indexed by SQL triggers. Addresses are indexed in their plain form, such as `10.0.0.1`, so identifier and prefix matching work for IP lookups. `url_pattern` or an overridden `url_for(object_id)` sets each result’s `url`; `url_pattern` inserts the object ID URL-encoded.

A `StoredField` is not searched. Its value is returned in each result’s `metadata` under the attribute name, for example to show a related object’s name next to the title; a null value leaves the key out. `dependencies` lists forward foreign key paths of up to six hops, such as `"country__region"`, and fields read through the path or any of its prefixes. Triggers on every table along the path keep the documents current when a related row changes or is repointed.

Search through the public registry.

```python
from pgsnoop import SearchContext, search

results = search.search(
    query="CP-1234",
    context=SearchContext(request=request),
    models=[Customer, Contract],
    filters={Customer: Customer.objects.filter(country__isnull=False)},
    limit=20,
)

payload = {"results": [result.as_dict() for result in results]}
```

`models` limits the search to the selected registrations. `filters` intersects model querysets with the existing access policy. With `hydrate=True`, search fetches instances in one query per represented model and applies the policy and filter again. `as_dict()` serializes the public result fields without walking the instance.

Use `search.search_response(...)` or `await search.asearch_response(...)` with the same arguments when the UI needs completion information. The `SearchResponse` exposes `.results` and `.complete`. If a deadline interrupted ranking, including supplemental fuzzy matching, `.complete` is false and `.results` contains the results available so far. A timeout during permission-query setup also returns an incomplete response. A completed search with an empty result list found no matches in the requested scope.

`search.lookup(references=[("customers.customer", 42), (Contract, contract_id)], context=...)` and `await search.alookup(...)` return indexed objects by reference, in the given order, with their current title and metadata, for example to show a user's saved favourites. They apply the same access policies and leave out references the user may no longer see or whose objects were deleted. Up to 200 references per call.

Reference lookups use a PostgreSQL statement timeout of 100 ms by default. Set `PGSNOOP_LOOKUP_TIMEOUT_MS` in Django settings to override it. The library respects a stricter pre-existing statement timeout and raises `LookupTimeout` if PostgreSQL cancels the lookup or a query in its policy setup.

## Authorization and ranking

`scope_queryset()` defaults to an empty queryset. Return a lazy queryset for the registered model on the supplied alias. Search compiles it into an SQL existence or membership predicate. Access changes take effect on subsequent searches without rewriting documents. Search uses the current statement snapshot on the primary and can see the caller’s writes when it uses the same connection. Separate connections see committed writes.

The queryset a policy receives starts from the model's default manager, so a manager that hides soft-deleted or other tenants' rows hides them in search, lookups, and hydration too. Set `manager = "all_objects"` on the index to start from another manager, for example one that includes archived rows for an audit search. Indexing always covers every row of the table.

Policies and filters with window calculations, grouping, slices, `DISTINCT ON`, or set operations are evaluated before search selects their primary keys. So are selected annotations other than Django's scalar expressions, such as a plain `Func` or `RawSQL` that could return a set; annotations like `Exists`, `Subquery`, `Case`, or `Lower` keep the faster correlated check. Keep the model's primary key in the projection for these querysets. Every arm of a combined queryset must use the same model and select its primary key in the same position. An unsupported projection raises `ImproperlyConfigured` before results can be returned.

Every projected title, description, keyword, and metadata value must be visible to anyone allowed to see the source object. When a related field has its own visibility rules, enforce those rules in the root policy or leave that field out of the index. Keep `SearchDocument`, `SearchKeyword`, and `OutboxEvent` on the operator side of your application. Build search suggestions through the same authorized search API.

The default tiers are exact identifier, identifier prefix, exact title, title prefix, full text, and trigram word similarity. A tier sorts by descending score, descending model `priority`, then ascending model label and object ID. Search deduplicates results and skips lower tiers when the authorized results fill the limit. For short identifier prefixes, a bounded keyword probe lets search stop early when authorized matches at the maximum boost fill the page.

Identifiers keep their individual boosts. Full-text field boosts from 1 to 10 map to PostgreSQL weights D (1–2), C (3–4), B (5–7), and A (8–10). The full-text strategy uses PostgreSQL’s `simple` configuration and lets you supply a different set of rank weights in D-to-A order. Trigram matching skips queries with fewer than four alphanumeric characters by default and uses the connection’s `pg_trgm.word_similarity_threshold`. If search finds no authorized model hit, single alphabetic words of at least seven letters can fall back to PostgreSQL's whole-word similarity threshold. Set `FuzzyMatch(whole_word_fallback=False)` to disable this fallback. [PostgreSQL trigram thresholds](https://www.postgresql.org/docs/15/pgtrgm.html#PGTRGM-GUC)

When an earlier tier finds an authorized model result, the built-in fuzzy stage gets up to 20 ms to find additional results. If it times out, search keeps completed tiers and can continue to later strategies or hydration within the remaining budget. When fuzzy matching is the first source of model results, it uses the usual search budget. Set `fuzzy_supplement_timeout_ms` in `SearchOptions` or `PGSNOOP_OPTIONS` to tune the cap. Use `None` to give supplemental fuzzy matching the usual budget as well.

`pgsnoop.strategies` exposes the built-in strategies and `DEFAULT_STRATEGIES`. Pass a sequence through `strategies=` to change the set. Custom strategies implement `SearchStrategy.match()` and return a `Match` with a Django predicate and numeric score expression. The engine intersects that predicate with the authorized documents.

For a command palette, use `IdentifierMatch(stop_on_unique=True)` in place of the exact identifier strategy when the application recognizes a complete identifier. If the exact tier yields one authorized model hit and would otherwise continue, search returns it without running lower tiers, including providers in those tiers. Zero or multiple authorized exact hits continue through the remaining strategies. Use `IdentifierMatch(prefix=True)` for a declared identifier prefix. `FuzzyMatch(fallback_only=True)` spends time on typo recovery only when earlier tiers found no authorized model hit.

For typeahead, add `FullTextPrefixMatch()` to `DEFAULT_STRATEGIES` in `strategies=`. It matches the final alphabetic word as a prefix once it has at least two letters. Earlier words are matched as whole terms. It uses the existing search vector and ranks after weighted whole-word full-text matches and before fuzzy matches, so a partly typed word such as `regional distrib` is answered from the GIN index before the more expensive trigram stage. A bounded scan in result order can settle dense prefixes. Sparse prefixes use candidate retrieval through the search vector and keep the same model priority and object ID tie order. When search already returns a final-word completion shorter than the minimum fuzzy length, it skips the supplemental fuzzy pass. The extra tier costs one statement for every search that reaches it without a full page. `FullTextPrefixMatch(fallback_only=True)` runs it only when earlier tiers found no authorized model hit, which keeps the gain for partly typed words and skips the statement after identifier, title, and whole-word hits.

For multi-model, multiword searches with a final word of at least five characters and no earlier model hits, the built-in text and fuzzy tiers can start with the live authorization querysets. If they yield at most 128 source rows, PostgreSQL scores the corresponding documents by key. Larger scopes use the indexed text query, as do set-sensitive, distinct, and locking policies. The authorization check and ranking run in the same statement and share the search budget.

## Index synchronization

### SQL triggers

The default `synchronization = "trigger"` projects fields from scalar columns, including forward foreign key paths declared in `dependencies`. The migration installs native PostgreSQL statement triggers with transition tables. Inserts, updates, and deletes through Django or SQL are captured in the same transaction, including bulk writes and `QuerySet.update()`. The central document uses the Django content type’s natural key, such as `customers.customer`, and a canonical object ID. This avoids reading or creating rows in `django_content_type` during searches and writes. [PostgreSQL trigger reference](https://www.postgresql.org/docs/15/sql-createtrigger.html)

The document table has a B-tree title key, a GIN search vector, and a trigram GIN index. A companion keyword table indexes normalized identifiers independently and supports both equality and prefix scans with a single B-tree pattern index. Normalization uses PostgreSQL lowercasing. The title and keyword keys store up to 512 characters, queries accept up to 511, and each declared field contributes up to 4,096 characters to the vector. The trigram text contains the first 16,384 characters of the combined fields.

Related-table triggers refresh roots that refer to the old or new related key. Writes to tables participating in these dependencies acquire the same exclusive transaction-level advisory lock. Updates acquire it only when the statement assigns a projected column, a foreign key in `dependencies`, or a key referenced by one. This serializes related writes and prevents a concurrent insert or repoint from missing a related update. These writes and maintenance use READ COMMITTED. Keep transactions short, and prefer direct fields or a different projection if this write contention is significant.

Update triggers refresh only rows whose projected values changed, compared by their text representation. Writes to other columns, such as status or timestamp updates from `QuerySet.update()`, leave documents and keywords untouched. Keyword rows are updated by difference, so unchanged identifiers are not rewritten.

For SQL indexes, use up to 32 fields on managed single-table models with integer, UUID, or bounded character primary keys. Forward dependencies require database constraints. Reverse or many-to-many paths, multi-table inheritance, direct writes to partitions, and trigger-disabled or `TRUNCATE` imports require explicit handling. Reconcile after an import, or rebuild if it may have changed existing documents. Trigger SQL resolves unqualified names using the database search path. Use the same trusted schema path for migrations, writes, reads, and maintenance.

### Python outbox

Set `synchronization = "outbox"` and generate triggers the same way. Override `render(instance)` when projection needs Python logic. It returns a `RenderedDocument` with declared field names mapped to strings or `None`, and optional JSON metadata.

```python
from pgsnoop import RenderedDocument, SearchIndex, TextField, search


@search.register(Article)
class ArticleSearch(SearchIndex[Article]):
    synchronization = "outbox"
    title = TextField("title")
    description = TextField("body")

    def scope_queryset(self, queryset, context):
        return queryset.filter(is_published=True)

    def render(self, article):
        return RenderedDocument(
            {"title": article.title, "description": summarize_plain_text(article.body)},
            {"section": article.section_slug},
        )
```

Source triggers deduplicate events per object and increment their revisions. A pending event hides any existing document until the new projection is published. Workers claim due batches with `FOR UPDATE SKIP LOCKED`, publish and acknowledge the claimed revision atomically, and retry failures with exponential backoff capped at an hour. Each failure is logged with its traceback on the `pgsnoop` logger; the event keeps only the exception type. Reconciliation leaves queued events and their backoff alone. A crash rolls back the claim and any uncommitted changes. Keep rendering local and free of side effects, since a worker holds the claimed rows during the batch and writers to the same objects can wait for it.

For inputs outside the supported dependency declarations, capture affected root IDs with an explicit database trigger or call `pgsnoop.outbox.enqueue()` inside the same transaction and on the same connection as the source change. All mutation paths for such inputs must participate, including bulk and raw SQL writers.

Run the worker and reconciliation from cron, a process supervisor, or a scheduler of your choice.

```sh
python manage.py pgsnoop_worker --batch-size 100 --batches 10
python manage.py pgsnoop_inspect
python manage.py pgsnoop_reconcile
python manage.py pgsnoop_rebuild customers.Customer
```

Reconciliation repairs missing, obsolete, and orphaned documents in batches. Use `pgsnoop_reconcile --full` to refresh existing same-version documents after suspected drift. Rebuild refreshes the selected indexes in place and drains due outbox work up to the captured queue boundary. A rebuild can temporarily hide Python documents that are awaiting refresh. Inspection reports versions, backlog, and retry counts.

When you change indexed fields or synchronization mode, bump `schema_version`. When the generated SQL changes, reverse the old trigger operations and install the newly generated ones in a new migration. Rebuild after deployment. Stop older Python workers during an incompatible renderer rollout. Search omits documents whose schema version differs from the current registration. Deployment checks detect missing extensions and missing, disabled, or out-of-date triggers.

## Connection settings

Search defaults to 20 results, with a configurable maximum of 100, a query length limit of 256 characters, and a 100 ms database query budget. Budget exhaustion can return partial results, and optional hydration can be incomplete. The budget limits PostgreSQL statements and later strategy execution. To save a round trip per tier, search re-arms the statement timeout only after a tenth of the budget, up to 10 ms, has passed, so a statement can exceed the budget by at most that amount. Connection setup, Python policy code, and inline provider work can add time.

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

## Async search

Await the async variants from ASGI views or async GraphQL resolvers. They need no extra packages; the `async` extra is kept for compatibility.

```python
results = await search.asearch(query="CP-1234", context=SearchContext(request=request))
answers = await search.asearch_deferred(query="CP-1234", context=SearchContext(request=request))
```

Django’s async ORM still runs queries in a thread and has no async transactions. `asearch()` runs the same search plan on psycopg async connections instead, with no thread hop. They use the connection settings of the search alias, including PgBouncer options, time zone, role, and isolation level. Each event loop keeps its own small pool without background tasks. Configure it with `PGSNOOP_ASYNC_POOL`, which defaults to `{"max_size": 10, "max_idle": 300}`: at most ten connections per loop and alias, and idle connections are replaced after 300 seconds. The pool closes with its event loop, so `asyncio.run()` and `async_to_sync()` calls from WSGI views or task workers leave no connections behind; a long-lived ASGI server can also call `await pgsnoop.aio.aclose()` at shutdown. Waiting for a free connection and connecting count against the search time budget; a search that cannot get one in time returns an incomplete response. Pooled connections are not health-checked on checkout. When one turns out to be closed, search discards the idle connections and retries once within the same budget.

Async search opens its own connections, so it reads committed data only and cannot see writes from an open Django transaction. Set `PGSNOOP_ASYNC_MODE = "thread"` in test settings: `asearch()` then runs the same plan on Django’s connection in its worker thread and sees the test’s transaction, so `TestCase` works. Native mode tests need `TransactionTestCase`. On Windows, psycopg requires a selector event loop.

Native async search runs on asyncio and on uvloop, for example under uvicorn with uvloop installed; the test suite runs on both. Trio is not supported, because psycopg's async connections need an asyncio event loop.

Policies and providers keep their synchronous interfaces. Override `async def ascope_queryset(queryset, context)` when a policy must await data before it returns its lazy queryset. The default calls `scope_queryset()`, which must not query the database in an async context. Providers can define `asearch(query, context, *, limit)` as a coroutine or an async generator. Async search runs a provider’s `search()` in Django’s sync thread otherwise, so sync providers run one after another; `asearch_deferred()` runs async deferred providers concurrently. A provider that raises or outlasts the search time budget is logged on the `pgsnoop` logger and skipped, and the response is marked incomplete; the database results stay. With `hydrate=True`, async search loads instances on the same async connection.

### Strawberry GraphQL

Install `pip install '.[strawberry]'` and add the fields to a query type.

```python
import strawberry
from pgsnoop.contrib.strawberry import deferred_search_field, search_field, search_response_field


@strawberry.type
class Query:
    search = search_field()
    search_response = search_response_field()
    ask = deferred_search_field()
```

`search(query: String!, limit: Int = 20)` returns `SearchResult` objects with `objectId`, `title`, `description`, `group`, `tier`, `score`, `model`, `provider`, `url`, and JSON `metadata`. `searchResponse` returns `{ hits, complete }`; `complete` is false when the time budget ran out or a provider failed, so a client can say that more results may exist. The default context passes the user to policies as `context.attributes["user"]`. A user that the view already resolved, for example from a DRF token, is used as is, and a lazy session user is loaded with `request.auser()`. Pass `context=` with an async function of `info` to add request-scoped facts, such as group memberships loaded once per request. Other keyword arguments, such as `models=` or `include_providers=`, go to `asearch()`; `query`, `limit`, and `context` are the field's own arguments and are rejected there.

## Providers and semantic search

Register an object implementing the typed `SearchProvider` interface with `search.register_provider(provider)`. Give it a unique `key`, a ranking `tier`, and a `deferred` flag. Its `search(query, context, *, limit)` method yields unique authorized `ProviderHit` records in descending score order with stable key ordering for ties. The provider owns its permission check and must apply it before taking its limit. Providers can supply a group, URL, and metadata.

Local page and action providers can run inline. External or AI providers should set `deferred = True` and be called explicitly through `search.search_deferred()` from a separate request or job. Regular search never calls deferred providers. A `models=` selection excludes inline providers by default. Pass `include_providers=True` to include them.

For optional semantic search, install `pip install '.[vector]'`, make the PostgreSQL pgvector extension available on the server, add `"pgsnoop.vector"` to `INSTALLED_APPS`, and run its migrations. The optional app stores 384-dimensional cosine embeddings with an HNSW index. Generate vectors outside the search request. Use `pgsnoop.vector.strategies.store_embedding(document_id, revision, vector)` to publish an embedding for its current document revision. Derive embeddings only from content visible to everyone authorized for the document.

```python
from pgsnoop.strategies import DEFAULT_STRATEGIES
from pgsnoop.vector.strategies import SemanticMatch

results = search.search(
    query="container freight",
    context=SearchContext(request=request),
    strategies=(*DEFAULT_STRATEGIES, SemanticMatch()),
    embedding=query_vector,
)
```

Semantic matches use the same authorization and pending-event predicates and ignore embeddings from older revisions. HNSW retrieval is approximate. Highly selective policies can reduce recall. PostgreSQL may choose an exact scan when the filtered set is small. [pgvector filtering documentation](https://github.com/pgvector/pgvector#filtering)

## PostgreSQL integration tests and benchmark

Point the test suite at a PostgreSQL server where the role can create a test database and install `pg_trgm`.

```sh
pip install -e '.[test]'
PGDATABASE=pgsnoop PGUSER=postgres python -m django test tests --settings=tests.settings
```

For the vector integration test, install the `vector` extra and make pgvector available to the test server, then set `PGSNOOP_TEST_VECTOR=1`. The suite covers live permission revocation, unauthorized fuzzy and metadata results, ranking, query counts, bulk and raw SQL mutations, transaction rollbacks, concurrent writes, outbox recovery, and index maintenance.

### Test the command palette

The GitLab `demo_browser` job runs the Django demo tests and Playwright against PostgreSQL. To run both locally, use a disposable PostgreSQL database and a `.venv` with `.[test]` installed. The browser test revokes and restores a permission on the seeded data.

```sh
export PGDATABASE=pgsnoop_browser PGSNOOP_DEMO_ROWS=0
createdb "$PGDATABASE"
.venv/bin/python -m django test demo --settings=demo.settings --noinput
.venv/bin/python -m django migrate --settings=demo.settings --noinput
.venv/bin/python -m django seed_demo --settings=demo.settings
npm --prefix demo/frontend ci
npm --prefix demo/frontend run build
npm --prefix demo/frontend exec -- playwright install chromium
npm --prefix demo/frontend run test:e2e
```

### Test the wheel in Wagtail

The downstream test installs the built wheel in a separate environment with the public wagtail.org project at a fixed commit. It uses Wagtail's public page policy to test inherited restrictions, publishing, bulk and raw SQL writes, related changes, and rollback. It also checks trigger migration generation and backfills a page that existed before the triggers were installed. [wagtail.org source](https://github.com/wagtail/wagtail.org)

Run it with a current `uv` and a disposable PostgreSQL server. The role needs permission to create a test database and install `pg_trgm`.

```sh
PGHOST=127.0.0.1 PGUSER=postgres bash tests/downstream/run_wagtail.sh
```

Pass a wheel path as the first argument to test an existing build. The GitLab publish job requires the downstream check to pass against the same wheel it will publish.

#### Simulate a larger Wagtail site

Run the same wheel against a generated page tree with published pages, drafts, and inherited privacy restrictions. The benchmark verifies results against Wagtail's public queryset, grades a labeled query set, and records p95, p99, and timeout counts with one client, eight clients, and eight clients during editorial publishing. The JSON report includes PostgreSQL execution plans for representative searches. The runner creates and removes a separate test database for this workload.

```sh
PGHOST=127.0.0.1 PGUSER=postgres \
  PGSNOOP_WAGTAIL_BENCHMARK_ROWS=150000 \
  PGSNOOP_WAGTAIL_BENCHMARK_REPORT=/tmp/wagtail-search-load.json \
  bash tests/downstream/run_wagtail.sh
```

The generated corpus exercises real Wagtail models and its public policy. Latency measures the synchronous search API, including construction of the policy queryset. It excludes HTTP and browser time. [Wagtail page queryset reference](https://docs.wagtail.org/en/stable/reference/pages/queryset_reference.html#public)

### Benchmark

For performance testing, create an empty disposable database.

```sh
export PGDATABASE=pgsnoop_bench
createdb "$PGDATABASE"
python -m django migrate --settings=tests.settings
python -m tests.benchmark --rows 120000 --repeats 50 --plans /tmp/pgsnoop-plans
```

The benchmark uses two models, 32 owners, and explicit access grants. It measures the public API and writes `EXPLAIN (ANALYZE, BUFFERS)` for the actual SQL at each executed tier. Use `--reuse` to repeat measurement against the same dataset.


On PostgreSQL 15.2 and Django 5.2.19, a warm local run over 120,003 documents measured 3.8–15.7 ms p95 for selective queries and misses, and 40.8 ms for broad full-text search. The plans used the keyword and title B-trees and the full-text and trigram GIN indexes. The broad term matched about 54,000 documents before authorization and ranking. These figures come from one client and one permission scope with JIT disabled. Measure with your data, policies, and traffic before setting a production latency target.

A separate 20,000-embedding run used HNSW for the authorized semantic shortlist.

### English relevance and concurrent load

The relevance benchmark grades 55 English queries against a small curated catalog, then runs the same queries and three broad search cases concurrently against the synthetic load dataset. Each run checks exact-ID ranking and verifies every returned document against the user's live policy. Positive cases contribute nDCG@10, MRR@10 and Recall@10. Negative cases are checked for unexpected results.

Use a fresh, disposable PostgreSQL database for each mode. The `english` run changes both the vector projection and the full-text query configuration inside the benchmark environment.

```sh
for configuration in simple english; do
    export PGDATABASE="pgsnoop_relevance_${configuration}"
    createdb "$PGDATABASE"
    python -m django migrate --settings=tests.settings
    python -m tests.relevance --configuration "$configuration" \
        --rows 120000 --clients 1 8 --repeats 5 --output "/tmp/pgsnoop-${configuration}.json"
done
```

The JSON report includes judgments, p50, p95 and p99 latency by query category, SQL cancellations, and searches whose returned IDs differ from the relaxed-budget reference. It also includes execution plans for the broad queries and any queries that experienced a SQL cancellation. The timed workload uses persistent connections, a 100 ms query budget, and read-only traffic. Pass `--fuzzy-supplement-timeout-ms 0` to compare with the usual budget for supplemental fuzzy matching.

### Release benchmarks

GitLab runs `wagtail_load`, `relevance_load`, and `cmdk_load` on scheduled pipelines. To run them on demand, set `PGSNOOP_RUN_RELEASE_BENCHMARKS=1` when starting a pipeline. The jobs keep their JSON reports for 30 days, including when a benchmark misses its targets. Create a GitLab pipeline schedule on the default branch to run the jobs automatically. [GitLab pipeline schedules](https://docs.gitlab.com/ci/pipelines/schedules/)

| Report | What it measures |
| --- | --- |
| `wagtail-load.json` | The packaged wheel on 150,000 generated Wagtail pages with one client, eight clients, and eight clients during publishing. Reports p95 and p99, incomplete searches, completed search throughput, and PostgreSQL statement time, buffer activity, and WAL. |
| `cmdk-relevance.json` | Ranked IDs and top-three success by query category on a 150,000-record catalog. The extra command-palette judgments cover aliases, word prefixes, misspellings, the same title across models, and sparse or denied access. |
| `cmdk-browser.json` | Chromium time from the final keystroke until fresh catalog results appear, together with the number of HTTP requests and any incomplete searches. |

For a local command-palette relevance report, run `python -m tests.relevance --cmdk --configuration simple --rows 150000 --clients 1 8 --repeats 5 --output cmdk-relevance.json` against a fresh migrated benchmark database. To record browser timings, use the [command palette test setup](#test-the-command-palette) with `PGSNOOP_DEMO_ROWS=150000` during seeding and set `PGSNOOP_BROWSER_BENCHMARK_REPORT` to an absolute output path before running the browser tests.

For the [Wagtail workload](#simulate-a-larger-wagtail-site), set `PGSNOOP_WAGTAIL_DATABASE_WORK=1` on a disposable server that preloads `pg_stat_statements`. Set `PGSNOOP_WAGTAIL_ENFORCE_OBJECTIVES=1` to fail the command when p95 reaches 100 ms, incomplete searches reach 1%, or a PostgreSQL timeout escapes the search API. To measure your deployment's database network latency, point `PGHOST` and `PGPORT` at a disposable server on the same network path as the application. [PostgreSQL statement statistics](https://www.postgresql.org/docs/15/pgstatstatements.html)
