# Operations

## Trigger migrations

Generate the synchronization migrations, review them, and apply them.

```sh
python manage.py pgsnoop_makemigrations
python manage.py migrate
python manage.py pgsnoop_rebuild customers.Customer
```

`pgsnoop_makemigrations` writes one migration per app with frozen, reversible trigger SQL and dependencies on every table that SQL reads. Run it again after changing an index: it removes the previous frozen SQL and installs the new version, and it removes the triggers of unregistered indexes. Use `--check` in CI.

`pgsnoop_sql app.Model` prints the SQL for review. The command renders PostgreSQL column types without connecting, so it also works with SQLite settings.

pgsnoop’s own migrations and the generated trigger migrations run only on PostgreSQL. On other databases they record the model state and create nothing, so a project can keep a SQLite test configuration. Search itself requires PostgreSQL.

## Deployment checks

`check --deploy` reports missing trigger migrations (`pgsnoop.E005`) and, with `--database`, missing, disabled, or out-of-date triggers in the database and a database encoding other than UTF-8.

```sh
python manage.py pgsnoop_makemigrations --check
python manage.py check --deploy --database default
```

| Check | Runs with | Reports |
| --- | --- | --- |
| `pgsnoop.E001` | `check` | An invalid index registration. |
| `pgsnoop.E002` | `check --deploy --database` | A database that is not PostgreSQL 14 or newer. |
| `pgsnoop.E003` | `check --deploy --database` | A missing `pg_trgm` extension. |
| `pgsnoop.E004` | `check --deploy --database` | Missing, disabled, or out-of-date synchronization triggers. |
| `pgsnoop.E005` | `check --deploy` | Missing or out-of-date trigger migrations. |
| `pgsnoop.E006` | `check --deploy --database` | A database encoding other than UTF-8. |
| `pgsnoop.E007` | `check --deploy --database` with `pgsnoop.vector` installed | A missing `vector` extension. |

## Workers and maintenance

Run the worker and reconciliation from cron, a process supervisor, or a scheduler of your choice.

```sh
python manage.py pgsnoop_worker --listen --heartbeat-file /tmp/pgsnoop-worker.heartbeat
python manage.py pgsnoop_worker --batch-size 100 --batches 10
python manage.py pgsnoop_inspect --max-lag 300
python manage.py pgsnoop_reconcile
python manage.py pgsnoop_rebuild customers.Customer
```

Outbox indexes need a running worker. [Background indexing](background-indexing.md) describes how it works, deployment recipes for Kubernetes, Docker and systemd with health checks and graceful shutdown, running it from an existing scheduler, monitoring, and failure handling. In short: with `--listen` the worker keeps running, wakes up on a notification on the `pgsnoop_outbox` channel that every write to an outbox index sends at commit, and checks for due work at least every `--poll-interval`. Without `--listen` it processes up to `--batches` batches and exits, which suits cron. `SIGTERM` and `SIGINT` stop it after the current batch. LISTEN needs a direct connection, not a pooler in transaction mode; see `--listen-database`. Several workers can run at once.

PostgreSQL serializes the commit step of transactions that notify. With eight concurrent writers committing single-row inserts on a loopback server, notifications cost about 4% of commit throughput (3,275 against 3,406 commits per second). To skip them, set the PostgreSQL parameter `pgsnoop.notify` to `off` for the database, a role, or the application's connections, for example with `ALTER DATABASE app SET pgsnoop.notify = off` or `"OPTIONS": {"options": "-c pgsnoop.notify=off"}`. Listening workers then find new work after at most `--poll-interval`.

To run the worker from another scheduler, call `pgsnoop.outbox.drain()` outside a transaction. It processes batches until nothing is due or `max_seconds` have passed and returns the totals as a `BatchResult`.

```python
from pgsnoop.outbox import drain

result = drain(max_seconds=50, batch_size=100)
```

Reconciliation repairs missing, obsolete, and orphaned documents in batches. Use `pgsnoop_reconcile --full` to refresh existing same-version documents after suspected drift. Rebuild refreshes the selected indexes in place and drains due outbox work up to the captured queue boundary. A rebuild can temporarily hide Python documents that are awaiting refresh. Inspection reports versions, backlog, and retry counts.

Run maintenance outside an existing transaction, on a connection with READ COMMITTED isolation. For trigger indexes with dependencies, maintenance takes the same lock as related writes; for outbox indexes it only queues events. Reconcile after a trigger-disabled or `TRUNCATE` import, or rebuild if it may have changed existing documents, see [Indexing](indexing.md#limits).

`pgsnoop_inspect --json` reports, per model, `expected_version`, document counts by schema `versions`, and the outbox `pending`, `due` and `failed` counts, `next_attempt`, `oldest_pending_age_seconds`, the `related_pending` changes not yet expanded and `oldest_related_age_seconds`. With `--max-lag SECONDS` it exits with status 1 when the oldest due event or unexpanded related change of the selected models is older than that. [Observability](observability.md#indexing-lag) describes `pgsnoop.outbox.lag()` for metrics. The [technical README](https://github.com/Tekpakma/django-pgsnoop/blob/main/TECHNICAL.md#index-writes-and-maintenance) explains how to alert on the queue age.

## Changing an index

When you change indexed fields or synchronization mode, bump `schema_version`. When the generated SQL changes, reverse the old trigger operations and install the newly generated ones in a new migration. Rebuild after deployment. Stop older Python workers during an incompatible renderer rollout. Search omits documents whose schema version differs from the current registration. Deployment checks detect missing extensions and missing, disabled, or out-of-date triggers.

`pgsnoop_makemigrations` writes the migration that removes the old trigger SQL and installs the new version.

## Upgrading pgsnoop

Read the upgrade notes in the [changelog](https://github.com/Tekpakma/django-pgsnoop/blob/main/CHANGELOG.md) before upgrading. A release that changes the generated trigger SQL says so there; regenerate the trigger migrations with `pgsnoop_makemigrations` and apply them. [Stability](stability.md) describes which releases may change the trigger SQL.

## Command reference

All commands that take `app.Model` labels act on every registered index when none is given. `--database` selects the write connection and defaults to `default`.

| Command | Arguments and options |
| --- | --- |
| `pgsnoop_makemigrations` | `[app_label ...]`, `--name` (migration name suffix, default `search_triggers`), `--check` (exit with status 1 if migrations are missing), `--dry-run` (show changes only), `--database` (alias whose settings name the tables) |
| `pgsnoop_sql` | `[app.Model ...]`, `--database`. Prints frozen `RunSQL` operations to copy into an explicit migration. |
| `pgsnoop_worker` | `[app.Model ...]`, `--batch-size` (1–1000, default 100), `--batches` (1–10000, default 10; without `--listen`), `--listen` (keep running and wake up on notifications), `--listen-database` (alias for the LISTEN connection, default `--database`), `--poll-interval` (seconds, default 10; the longest wait with `--listen`), `--max-seconds` (stop after this long), `--heartbeat-file` (touched at start, after every batch and while idle), `--database`. Processes due Python indexing revisions; safe to run from cron or concurrently. Stops after the current batch on `SIGTERM` or `SIGINT`; exits with status 1 only for configuration errors. See [Background indexing](background-indexing.md#running-the-worker). |
| `pgsnoop_inspect` | `[app.Model ...]`, `--json`, `--max-lag` (seconds; exit with status 1 when the oldest due outbox work is older), `--database` |
| `pgsnoop_reconcile` | `[app.Model ...]`, `--batch-size` (1–10000, default 500), `--full`, `--database` |
| `pgsnoop_rebuild` | `[app.Model ...]`, `--batch-size` (default 500), `--database`. Always refreshes all documents and then drains due outbox revisions of the selected indexes. |
