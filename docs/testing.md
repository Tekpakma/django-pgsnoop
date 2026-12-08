# Testing and benchmarks

## PostgreSQL integration tests

Point the test suite at a PostgreSQL server where the role can create a test database and install `pg_trgm`.

```sh
pip install -e '.[test]'
PGDATABASE=pgsnoop PGUSER=postgres python -m django test tests --settings=tests.settings
```

For the vector integration test, install the `vector` extra and make pgvector available to the test server, then set `PGSNOOP_TEST_VECTOR=1`. Set `PGSNOOP_TEST_UVLOOP=1` with `uvloop` installed to run every event loop in the suite on uvloop. The suite covers live permission revocation, unauthorized fuzzy and metadata results, ranking, query counts, bulk and raw SQL mutations, transaction rollbacks, concurrent writes, outbox recovery, and index maintenance.

The test settings set `PGSNOOP_STATEMENT_CACHE_VERIFY = True`: every statement taken from the [statement cache](performance.md#statement-cache) is compiled again and compared, and a difference in SQL or parameters fails the test. `tests/test_statement_cache.py` also runs searches over many query shapes, users, strategies, filters, limits and randomized inputs with the cache disabled and twice with it enabled, synchronously, natively async and in threads, and requires identical statements and results.

GitLab runs the suite on Python 3.11 with Django 5.2 and PostgreSQL 14, Python 3.12 with Django 6.0 and PostgreSQL 16, and Python 3.14 with Django 6.1 and PostgreSQL 18, plus pgvector and uvloop jobs on Python 3.13 with Django 6.1.

In your own project's tests, set `PGSNOOP_ASYNC_MODE = "thread"` so that async search sees the test transaction, see [Async search](async.md#thread-mode-for-tests).

## Test the command palette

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

[Demo](demo.md) describes the command palette itself.

## Test the wheel in Wagtail

The downstream test installs the built wheel in a separate environment with the public wagtail.org project at a fixed commit. It uses Wagtail's public page policy to test inherited restrictions, publishing, bulk and raw SQL writes, related changes, and rollback. It also checks trigger migration generation and backfills a page that existed before the triggers were installed. [wagtail.org source](https://github.com/wagtail/wagtail.org)

Run it with a current `uv` and a disposable PostgreSQL server. The role needs permission to create a test database and install `pg_trgm`.

```sh
PGHOST=127.0.0.1 PGUSER=postgres bash tests/downstream/run_wagtail.sh
```

Pass a wheel path as the first argument to test an existing build. The GitLab publish job requires the downstream check to pass against the same wheel it will publish.

### Simulate a larger Wagtail site

Run the same wheel against a generated page tree with published pages, drafts, and inherited privacy restrictions. The benchmark verifies results against Wagtail's public queryset, grades a labeled query set, and records p95, p99, and timeout counts with one client, eight clients, and eight clients during editorial publishing. The JSON report includes PostgreSQL execution plans for representative searches. The runner creates and removes a separate test database for this workload.

```sh
PGHOST=127.0.0.1 PGUSER=postgres \
  PGSNOOP_WAGTAIL_BENCHMARK_ROWS=150000 \
  PGSNOOP_WAGTAIL_BENCHMARK_REPORT=/tmp/wagtail-search-load.json \
  bash tests/downstream/run_wagtail.sh
```

The generated corpus exercises real Wagtail models and its public policy. Latency measures the synchronous search API, including construction of the policy queryset. It excludes HTTP and browser time. [Wagtail page queryset reference](https://docs.wagtail.org/en/stable/reference/pages/queryset_reference.html#public)

## Benchmark

For performance testing, create an empty disposable database.

```sh
export PGDATABASE=pgsnoop_bench
createdb "$PGDATABASE"
python -m django migrate --settings=tests.settings
python -m tests.benchmark --rows 120000 --repeats 50 --plans /tmp/pgsnoop-plans
```

The benchmark uses two models, 32 owners, and explicit access grants. It measures the public API and writes `EXPLAIN (ANALYZE, BUFFERS)` for the actual SQL at each executed tier. Use `--reuse` to repeat measurement against the same dataset.

[Performance](performance.md#measured-results) lists the results of a reference run.

`tests.benchmark_access` compares compiled policies with [access keys](authorization.md#access-keys) on its own inventory of six models that reach a group through up to four foreign keys. In an empty, migrated database it loads about 71,500 documents and reports, per case, user and path, the statements, their planning time from `EXPLAIN (SUMMARY)`, the Python time outside the statements, the latency and the incomplete responses:

```sh
python -m tests.benchmark_access --addresses 50000 --repeats 30
python -m tests.benchmark_access --reuse --random-page-cost 1.1
python -m tests.benchmark_access --reuse --statement-cache-size 0
python -m tests.benchmark_access --reuse --server-side-binding --prepare-threshold 5
```

Both benchmarks accept `--statement-cache-size`, `0` to compile every statement, and `tests.benchmark` accepts `--timeout-ms` for the search budget, 100 by default. With `--server-side-binding`, the access benchmark also reports how many executions of prepared statements used a generic plan.

`tests.benchmark_worker` measures the [outbox worker](background-indexing.md). In an empty, migrated database it loads `--objects` virtual addresses, which reach their group through three foreign keys and store it as an access key, and as many articles with a Python renderer. It reports documents per second, and statements and transactions per document, for draining the inserts, for a fan-out that moves every network to another group, and for `pgsnoop_rebuild` with unchanged and with changed documents:

```sh
python -m tests.benchmark_worker --objects 10000 --batch-size 100
```

[Performance](performance.md#background-indexing) lists the results of a reference run.

[Performance](performance.md#policies-that-join-many-tables) lists the results of a reference run.

## English relevance and concurrent load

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

## Release benchmarks

GitLab runs `wagtail_load`, `relevance_load`, and `cmdk_load` on scheduled pipelines. To run them on demand, set `PGSNOOP_RUN_RELEASE_BENCHMARKS=1` when starting a pipeline. The jobs keep their JSON reports for 30 days, including when a benchmark misses its targets. Create a GitLab pipeline schedule on the default branch to run the jobs automatically. [GitLab pipeline schedules](https://docs.gitlab.com/ci/pipelines/schedules/)

| Report | What it measures |
| --- | --- |
| `wagtail-load.json` | The packaged wheel on 150,000 generated Wagtail pages with one client, eight clients, and eight clients during publishing. Reports p95 and p99, incomplete searches, completed search throughput, and PostgreSQL statement time, buffer activity, and WAL. |
| `cmdk-relevance.json` | Ranked IDs and top-three success by query category on a 150,000-record catalog. The extra command-palette judgments cover aliases, word prefixes, misspellings, the same title across models, and sparse or denied access. |
| `cmdk-browser.json` | Chromium time from the final keystroke until fresh catalog results appear, together with the number of HTTP requests and any incomplete searches. |

For a local command-palette relevance report, run `python -m tests.relevance --cmdk --configuration simple --rows 150000 --clients 1 8 --repeats 5 --output cmdk-relevance.json` against a fresh migrated benchmark database. To record browser timings, use the [command palette test setup](#test-the-command-palette) with `PGSNOOP_DEMO_ROWS=150000` during seeding and set `PGSNOOP_BROWSER_BENCHMARK_REPORT` to an absolute output path before running the browser tests.

For the [Wagtail workload](#simulate-a-larger-wagtail-site), set `PGSNOOP_WAGTAIL_DATABASE_WORK=1` on a disposable server that preloads `pg_stat_statements`. Set `PGSNOOP_WAGTAIL_ENFORCE_OBJECTIVES=1` to fail the command when p95 reaches 100 ms, incomplete searches reach 1%, or a PostgreSQL timeout escapes the search API. To measure your deployment's database network latency, point `PGHOST` and `PGPORT` at a disposable server on the same network path as the application. [PostgreSQL statement statistics](https://www.postgresql.org/docs/15/pgstatstatements.html)
