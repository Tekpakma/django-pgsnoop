# Background indexing

pgsnoop keeps each index current in one of two ways. Trigger mode renders documents with SQL inside the writing transaction. Outbox mode queues the change and a worker renders it after commit. This page explains the difference and how to run, deploy, and monitor the worker.

## Trigger mode and outbox mode

| | `synchronization = "trigger"` | `synchronization = "outbox"` |
| --- | --- | --- |
| Where documents are rendered | In SQL, inside the writing transaction | In Python, by `pgsnoop_worker` after commit |
| What a write pays | Renders every affected document before it returns, including every root that reaches a changed related row | Upserts one queue row per changed root, or appends one per changed related row |
| Locks with `dependencies` | One exclusive advisory lock for all writes to the participating tables, held until commit | None |
| Search after a write | Current when the write commits | Lags until a worker has run, typically milliseconds with `--listen` |
| Projections | Columns of the model and its forward foreign keys | Any Python logic in `render()` |
| Needs a running worker | No | Yes |

Trigger mode blocks writes. Every write renders the documents it affects before it returns, and with `dependencies`, writes to any participating table wait for each other until commit. Renaming a row that 10,000 indexed objects reference re-renders all 10,000 inside the `UPDATE`.

Outbox mode does no indexing work in the write. The index lags instead. A worker renders each object again from committed data.

### Guarantees in outbox mode

- **Every committed change is rendered.** A change to an indexed object, or to a row it reaches through `dependencies`, queues an event in the writing transaction. The event becomes visible to workers when that transaction commits, and stays queued until a worker publishes it.
- **The newest revision wins.** Each write to a queued object increments the event's revision. A worker publishes a document only if the revision it rendered is still the current one. An older render never overwrites a newer one.
- **At least once.** An object can be rendered more than once: after a newer write replaced the revision being rendered, or after a worker died and its lease ran out. Keep `render()` free of side effects.
- **Lag, not inconsistency.** While an event is pending, search and lookup leave that object's document out. After a change to a related row, documents keep their previous content until the worker has expanded the change to the affected objects, and are left out from then until they are republished.
- **Authorization stays live.** Policies are evaluated at query time on live data in both modes. A lagging index never shows an object to a user who may not see it. It can show an object's previous field values until the worker catches up.

### Choosing a mode

Use trigger mode when search must reflect a write as soon as it commits, the projection is plain columns, and writes to the tables in `dependencies` are rare or not concurrent.

Use outbox mode when rendering needs Python, when related rows fan out to many indexed objects, or when write latency and concurrency matter more than a short indexing delay. Each index chooses its own mode. A table that is also a dependency of a trigger-mode index still takes that index's lock.

## Running the worker

```sh
python manage.py pgsnoop_worker --listen --heartbeat-file /tmp/pgsnoop-worker.heartbeat
```

| Option | Default | Meaning |
| --- | --- | --- |
| `app.Model ...` | all | Process only these indexes. |
| `--listen` | off | Keep running and wake up on notifications from writes. Without it, the worker processes up to `--batches` batches and exits. |
| `--poll-interval SECONDS` | 10 | With `--listen`, the longest wait without a notification. Retries become due and work is found even if a notification is lost. |
| `--max-seconds SECONDS` | none | Stop after this long, for example when a scheduler restarts the worker. |
| `--batch-size N` | 100 | Events leased and rendered per batch, 1 to 1000. |
| `--batches N` | 10 | Without `--listen`, the most batches per run. |
| `--heartbeat-file PATH` | none | Touch this file at start, after every batch, and while idle at least every `min(--poll-interval, 30 s)`. |
| `--database ALIAS` | `default` | The database to index. |
| `--listen-database ALIAS` | `--database` | The database alias for the LISTEN connection, for example one that bypasses a connection pooler. |

Configuration errors, such as an invalid option, an unknown model or alias, or a heartbeat file that cannot be written, exit with status 1. Errors while indexing are logged with their traceback at `ERROR` on the `pgsnoop` logger, and the worker continues after the poll interval. The worker logs its options at start and its totals at stop at `INFO`, and the counts of each batch at `DEBUG`.

### Several workers

Run as many workers as the rendering load needs, on one host or many. Each batch starts by leasing due events with `FOR UPDATE SKIP LOCKED`, so workers never take the same event and never wait for each other.

### Leases and acknowledgement

A worker leases a batch in one short statement and makes those events due again 60 seconds later, in case the worker dies. It then reads the batch's objects with one query per model, renders each object without holding a lock on the event, and publishes the rendered documents together in a short transaction, up to 100 at a time and at the latest after a second of rendering. The transaction removes each event only if its revision is unchanged, and commits only the documents whose events it removed. A write during the render makes a new revision that is due at once, and the outdated render is discarded. Writes never wait for a render.

The query that reads a batch is the one rendering has always used: the model's base manager, with `select_related()` over the index's `dependencies`, filtered to the batch's primary keys. An object it does not return was deleted, and its document is removed. Values that `render()` reads beyond those paths, such as reverse relations, still cost a query per object.

### Graceful shutdown

On `SIGTERM` or `SIGINT` the worker finishes the batch it is rendering, leases nothing more, closes its LISTEN connection and exits with status 0. A second signal stops it at once. Give the worker a shutdown grace period longer than its slowest batch. If it is killed during a batch anyway, the unpublished events of that batch become due again when their lease ends.

### LISTEN and polling

Every write to an outbox index sends a notification on the `pgsnoop_outbox` channel when its transaction commits; PostgreSQL sends it once per transaction. A listening worker wakes up within milliseconds. It also checks for due work after every `--poll-interval`, so lost notifications only add delay.

The worker listens on a dedicated connection of its own. LISTEN does not work through a pooler in transaction mode, such as PgBouncer with `pool_mode = transaction`: the session that listens is handed to other clients. Point `--listen-database` at a database alias that connects to PostgreSQL directly, or rely on polling. If the LISTEN connection cannot be opened or breaks, the worker logs one warning, polls, and tries to listen again after each poll interval.

PostgreSQL serializes the commit step of transactions that notify. In a measurement with eight concurrent writers, notifications cost about 4% of commit throughput. To turn them off, set the PostgreSQL parameter `pgsnoop.notify` to `off` for the database, a role, or the application's connections. Workers then find new work after at most `--poll-interval`.

```sql
ALTER DATABASE app SET pgsnoop.notify = off;
```

## Deployment recipes

The recipes run one long-lived worker process with a heartbeat-based health check and a shutdown grace period. The heartbeat file is touched while idle at least every `min(--poll-interval, 30 s)` and after every batch, so a two-minute freshness check suits the defaults. Allow more if a single batch can take longer to render.

### Kubernetes

```yaml
apiVersion: apps/v1
kind: Deployment
metadata:
  name: search-indexer
spec:
  replicas: 2
  selector:
    matchLabels:
      app: search-indexer
  template:
    metadata:
      labels:
        app: search-indexer
    spec:
      terminationGracePeriodSeconds: 60
      containers:
        - name: worker
          image: registry.example.com/myapp:1.2.3
          command:
            - python
            - manage.py
            - pgsnoop_worker
            - --listen
            - --heartbeat-file=/tmp/pgsnoop-worker.heartbeat
          livenessProbe:
            exec:
              command:
                - sh
                - -c
                - find /tmp/pgsnoop-worker.heartbeat -mmin -2 | grep -q .
            initialDelaySeconds: 30
            periodSeconds: 30
          resources:
            requests:
              cpu: 100m
              memory: 256Mi
```

Kubernetes sends `SIGTERM` and waits `terminationGracePeriodSeconds` before it kills the container. Run the worker as the container's main process, or through an init that forwards signals, so the signal reaches it.

### Docker Compose and Swarm

```yaml
services:
  search-indexer:
    image: registry.example.com/myapp:1.2.3
    command: python manage.py pgsnoop_worker --listen --heartbeat-file=/tmp/pgsnoop-worker.heartbeat
    restart: unless-stopped
    stop_signal: SIGTERM
    stop_grace_period: 60s
    healthcheck:
      test: ["CMD-SHELL", "find /tmp/pgsnoop-worker.heartbeat -mmin -2 | grep -q ."]
      interval: 30s
      timeout: 5s
      start_period: 30s
      retries: 3
    deploy:
      replicas: 2
      restart_policy:
        condition: any
```

Compose ignores `deploy` and uses `restart`; Swarm uses `deploy.restart_policy` and replaces unhealthy tasks.

### systemd

```ini
[Unit]
Description=pgsnoop background indexing
After=network-online.target postgresql.service
Wants=network-online.target

[Service]
User=app
WorkingDirectory=/srv/app
Environment=DJANGO_SETTINGS_MODULE=app.settings
ExecStart=/srv/app/.venv/bin/python manage.py pgsnoop_worker --listen --heartbeat-file=/run/app/pgsnoop-worker.heartbeat
RuntimeDirectory=app
Restart=always
RestartSec=5
KillSignal=SIGTERM
TimeoutStopSec=60

[Install]
WantedBy=multi-user.target
```

systemd sends `SIGTERM`, waits `TimeoutStopSec`, and restarts the worker if it exits. A monitoring agent can check the heartbeat file's age the same way as the container health checks.

## Running from an existing scheduler

If you already run a task scheduler, call `pgsnoop.outbox.drain()` from it outside a transaction. It processes batches until nothing is due or `max_seconds` have passed and returns the totals as a `BatchResult`.

With Celery beat:

```python
from celery import shared_task

from pgsnoop.outbox import drain


@shared_task(ignore_result=True)
def index_search_outbox():
    drain(max_seconds=50)


# settings.py
CELERY_BEAT_SCHEDULE = {
    "index-search-outbox": {"task": "app.tasks.index_search_outbox", "schedule": 60.0},
}
```

With cron, start a listening worker every minute that stops before the next one starts:

```sh
* * * * * cd /srv/app && .venv/bin/python manage.py pgsnoop_worker --listen --max-seconds 55
```

A systemd timer works the same way with `OnCalendar=minutely` and the same command in a `Type=oneshot` service. Several overlapping runs are safe.

A long-running listening worker is preferred. A scheduled run picks up a change only at its next start, so the search lags by up to the schedule interval, and pending documents stay hidden that long. A listening worker publishes within milliseconds of the commit.

## Monitoring and alerting

- `pgsnoop.outbox.lag()` returns the number of due events, related changes not yet expanded, and `oldest_seconds`, the age of the oldest of them. Export it as a gauge, see [Observability](observability.md#indexing-lag).
- `pgsnoop_inspect --json` reports pending, due and failing events, the next attempt and backlog ages per model.
- `pgsnoop_inspect --max-lag SECONDS` exits with status 1 and a short message when the oldest due event or unexpanded related change is older than `SECONDS`, for cron checks and monitoring agents. It still prints the report.
- The `search_completed` signal and the OpenTelemetry spans report search latency and completion, see [Observability](observability.md).

With a listening worker, `oldest_seconds` normally stays below a second. A warning at 60 seconds and a critical alert at 5 minutes, each sustained for a few minutes, catch a stopped worker or a backlog without reacting to a single slow batch. A `failed` count in `pgsnoop_inspect` that stays above zero points to a renderer that keeps raising. Alert on it separately, because a failing event waits for its backoff and is not due in between.

```sh
python manage.py pgsnoop_inspect --max-lag 300 > /dev/null || notify-on-call "search indexing is behind"
```

## Failures

- **Renderer errors.** An exception in `render()` or while writing the document is logged with its traceback at `WARNING` on the `pgsnoop` logger, together with the model and object ID. The event keeps the exception type and is retried after 2, 4, 8 seconds and so on, up to an hour between attempts. The object's document stays out of search until a render succeeds. Other documents of the batch are not held back: when writing a group of documents fails, the worker writes each of them on its own, so only the failing ones are retried.
- **Events that keep failing.** Fix the renderer or the data and deploy. The next attempt follows the backoff. A new write to the object, or `pgsnoop.outbox.enqueue(Model, [object_id])`, makes it due at once.
- **Reconciliation as a safety net.** `pgsnoop_reconcile` queues objects whose document is missing or obsolete and removes orphaned documents. Run it after imports that bypass triggers, such as `TRUNCATE` or a load with triggers disabled, and on a schedule if you want a periodic check.
- **Upgrades.** Apply pgsnoop's migrations and the regenerated trigger migrations, and deploy the new worker together with them. When a release changes how events are processed, the changelog's upgrade notes say so. When you change a renderer incompatibly, bump `schema_version`, stop the old workers during the rollout, and run `pgsnoop_rebuild`, see [Operations](operations.md#changing-an-index).
- **Lost workers.** A killed worker leaves no locks behind. Its leased events are due again after 60 seconds.

## Tests

In tests, call `drain()` after the writes whose documents you want to search:

```python
from pgsnoop.outbox import drain


def test_article_is_searchable(self):
    article = Article.objects.create(title="Harbour cranes")
    drain()
    hits = search.search(query="harbour", context=context)
    assert [hit.object_id for hit in hits] == [str(article.pk)]
```

In a `TestCase`, the whole test runs in one transaction that is rolled back. The triggers' outbox rows are visible in that transaction, so `drain()` on the same connection works. No notification is ever sent because nothing commits, and other connections, such as a worker thread or native async search, see none of the test's rows. Use `TransactionTestCase` for tests that run a worker in another thread, test LISTEN, or use concurrent connections. With async search in tests, see [thread mode](async.md#thread-mode-for-tests).
