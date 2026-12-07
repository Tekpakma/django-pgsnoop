# Changelog

## 1.0.0 (unreleased)

Release candidate `1.0.0rc1` contains everything below.

### Upgrade notes

- **Regenerate the trigger migrations** with `pgsnoop_makemigrations` and apply them. The
  trigger sync functions now plan each call for its actual IDs; until then `check --deploy`
  reports the old triggers as out of date.
- Migration `pgsnoop.0002_outbox_queued_at` adds a column to the outbox table and briefly needs
  an exclusive lock on it. Stop `pgsnoop_worker` during the migration, or writes to
  outbox-indexed models wait behind a running batch.
- Policies now start from the model's **default manager** instead of the base manager, so a
  manager that hides soft-deleted rows also hides them in search. Set `manager = "..."` on an
  index to start from another manager.
- `PGSNOOP_ASYNC_POOL` accepts `max_size` and `max_idle`; `min_size` is ignored, other options
  raise `ImproperlyConfigured`. `psycopg-pool` is no longer needed; the `async` extra is empty.
- The missing-`vector`-extension check is now `pgsnoop.E007`; it shared `pgsnoop.E005` with the
  trigger migration check. Update `SILENCED_SYSTEM_CHECKS` if you silenced either.
- The search database must use the UTF-8 encoding; `check --deploy --database` reports other
  encodings as `pgsnoop.E006`.

### Changes

- Identifier and title prefixes are matched as byte-order ranges instead of `LIKE`, so a
  generic plan of a server-side prepared statement keeps using the B-tree index (31.8 ms ->
  0.8 ms for an identifier prefix statement). The ranges need a UTF-8 database.
  `docs/performance.md` describes settings for prepared statements and PgBouncer.
- `FullTextPrefixMatch(fallback_only=True)` runs the final-word prefix tier only when earlier
  tiers found no authorized model hit. The tier stays opt-in: as a default it ran one more
  statement per search and raised incomplete searches under eight-client load.
- Async search keeps its own small connection pool per event loop without background tasks. It
  closes with the loop, so `asyncio.run()` and `async_to_sync()` from WSGI views and task
  workers no longer leak connections. Waiting for and opening a connection count against the
  time budget; a retry after a dropped connection keeps the original budget.
- Search settings no longer leak into the caller's transaction when autocommit is off.
- A provider that raises or outlasts the time budget is logged on the `pgsnoop` logger and
  skipped; the database results stay and the response is marked incomplete. Deferred providers
  fail independently. Hits without a finite numeric score are skipped.
- Trigger sync functions use `plan_cache_mode = force_custom_plan`: repeated bulk writes no
  longer slow down 5–10× once PostgreSQL switches to a generic plan.
- Scopes too large for the scope-first probe are remembered for a minute, which saves the
  probe on the following searches (about 20% on selective multi-word searches).
- Policies with window functions, grouping, `DISTINCT ON` or set operations are evaluated
  before their primary keys are selected; unsupported projections fail closed. Policies that
  filter on scalar annotations such as `annotate(shared=Exists(...))` keep the correlated
  check (an identifier search went from 16.1 to 6.7 ms p50 in the benchmark).
- Scope-first ranking for small authorized scopes, a capped supplemental fuzzy stage, a short
  word-prefix probe, and completion status: `search_response()`, `asearch_response()` and the
  Strawberry `search_response_field()` report whether the search finished.
- Policy and lookup timeouts fail closed and keep the caller's transaction intact.
- `url_pattern` inserts the object ID URL-encoded.
- Outbox failures are logged with their traceback; reconciliation no longer resets the retry
  backoff of failing events.
- Clear errors for unregistered models, non-string queries and unencodable text, and for
  Strawberry field options that collide with the field's own arguments.
- Tests run against PostgreSQL 14, 16 and 18, with pgvector, and with uvloop as the event loop.
- Favourites: the optional app `pgsnoop.contrib.favorites` saves objects per user and lists
  them in order with current data through `lookup()`, leaving out what the user may no longer
  see. Targets are registered models, providers, or names from `PGSNOOP_FAVORITES["targets"]`.
- Observability: the `pgsnoop.observability.search_completed` signal reports duration,
  statements, time per tier, results, completion and failed providers of every search, and
  with the new `otel` extra each search records an OpenTelemetry span with the same figures.
- `pgsnoop_makemigrations <app_label>` honours the app label; it wrote migrations for every app
  and `--check app_label` failed on changes elsewhere.
- Documentation site with an API reference, a stability policy (`docs/stability.md`) and
  `SECURITY.md`. The package passes mypy; CI also checks branch coverage, runs the suite through
  PgBouncer in transaction mode, and audits dependencies.

## 0.1.0

First release.

- Multi-model search over a central PostgreSQL index: exact and prefix identifier matches,
  titles, full text and fuzzy (trigram) matches, ranked in strict tiers.
- Authorization before ranking: each index's `scope_queryset()` or `ascope_queryset()` limits
  results in SQL, so limits and scores only see what the user may see.
- Synchronization by PostgreSQL statement triggers in the same transaction as every write,
  including bulk writes and raw SQL, or by a Python outbox with workers.
- `TextField` and `KeywordField` (identifiers, IP addresses) with boosts; `StoredField` values
  returned in each result's `metadata` without being searched.
- `dependencies` over forward foreign key paths of up to six hops, with refresh and guard
  triggers on every table along the path.
- `url_pattern` and `url_for()` for result links.
- `pgsnoop_makemigrations` writes frozen, reversible trigger migrations; `--check` for CI and
  `check --deploy` for missing or outdated triggers. `pgsnoop_rebuild`, `pgsnoop_reconcile`,
  `pgsnoop_inspect`, `pgsnoop_sql` and `pgsnoop_worker` for maintenance.
- Native async search on psycopg connection pools (`async` extra), and
  `PGSNOOP_ASYNC_MODE = "thread"` for tests.
- `search.lookup()` and `alookup()` fetch indexed objects by reference under the same policies,
  e.g. for saved favourites.
- Providers and deferred providers, e.g. for AI answers, and optional pgvector semantic search
  (`vector` extra).
- Strawberry GraphQL field helpers (`strawberry` extra).
- Django 5.2 to 6.1, Python 3.11 to 3.14, PostgreSQL 14 and newer (15 and newer with Django 6).
