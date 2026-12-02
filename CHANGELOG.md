# Changelog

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
