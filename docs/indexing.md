# Indexing

Each registered model is projected into a central PostgreSQL document table. Index updates run in the source transaction through SQL triggers, or are queued in a PostgreSQL outbox and rendered by workers after commit.

## Index declaration

A `SearchIndex` subclass registered with `@search.register(Model)` in an app's `search_indexes.py` declares the projection.

| Attribute | Default | Meaning |
| --- | --- | --- |
| `TextField(source, boost=1)` | | A searched text field. `boost` is an integer from 1 to 10. |
| `KeywordField(source, boost=1)` | | An identifier with its own exact and prefix matching score. |
| `StoredField(source)` | | A value returned in `metadata`, not searched. |
| `AccessKey(*sources, namespace=None)` | | Keys stored with the document that search authorizes with, see [Access keys](authorization.md#access-keys). |
| `synchronization` | `"trigger"` | `"trigger"` for SQL projection or `"outbox"` for Python rendering. |
| `dependencies` | `()` | Forward foreign key paths the projection reads. |
| `schema_version` | `1` | Bump it when the projection changes, see [Operations](operations.md#changing-an-index). |
| `priority` | `0` | Breaks ties between models within a tier, see [Ranking](search.md#ranking). |
| `group` | `None` | Group label of the results. `None` uses the model label, such as `customers.customer`. |
| `url_pattern` | `None` | For example `"/customers/{object_id}"`. |
| `manager` | `None` | Manager the policy starts from, see [Authorization](authorization.md#starting-manager). |

Field sources are attribute paths such as `"name"` or `"country__name"`. Every index declares `title` as a `TextField`; it supplies the result's title. An optional `description`, also a `TextField`, supplies the result's description.

### Field types

Text, character, integer, UUID, boolean, decimal, and `GenericIPAddressField` columns can be indexed by SQL triggers. Addresses are indexed in their plain form, such as `10.0.0.1`, so identifier and prefix matching work for IP lookups.

### Result links

`url_pattern` or an overridden `url_for(object_id)` sets each result’s `url`; `url_pattern` inserts the object ID URL-encoded.

### Stored fields and metadata

A `StoredField` is not searched. Its value is returned in each result’s `metadata` under the attribute name, for example to show a related object’s name next to the title; a null value leaves the key out.

### Dependencies

`dependencies` lists forward foreign key paths of up to six hops, such as `"country__region"`, and fields read through the path or any of its prefixes. Triggers on every table along the path keep the documents current when a related row changes or is repointed: synchronously with `synchronization = "trigger"`, through the worker with `"outbox"`.

### Trigger or outbox

| | `"trigger"` | `"outbox"` |
| --- | --- | --- |
| Rendering | SQL, in the writing transaction | Python `render()`, by a worker after commit |
| Search after a write | Current at commit | Lags until the worker has run |
| Cost of a write | Renders every affected document, including all roots that reach a changed related row | Appends one queue row per changed row; no rendering |
| Locks with `dependencies` | One exclusive advisory lock for all writes to participating tables, held until commit | None |
| Writer isolation level | READ COMMITTED for related writes | Any |

Trigger mode blocks writes: a write renders documents before it returns, and with dependencies every write to a participating table waits for every other one until it commits. Renaming a country that 10,000 customers reference re-renders 10,000 documents inside the `UPDATE`. Outbox mode does no indexing work in the write and takes no lock for it: a write only upserts or appends queue rows, and the index lags instead. Authorization is evaluated on live data at query time in both modes, so a lagging index never shows an object to a user who may not see it. It can show an object's previous field values until the worker catches up. With [access keys](authorization.md#access-keys), lagging keys can also hide an object that moved into a user's scope until it is rendered again, but never show one the user may not see. [Background indexing](background-indexing.md#trigger-mode-and-outbox-mode) covers the guarantees and how to choose.

## SQL triggers

The default `synchronization = "trigger"` projects fields from scalar columns, including forward foreign key paths declared in `dependencies`. The migration installs native PostgreSQL statement triggers with transition tables. Inserts, updates, and deletes through Django or SQL are captured in the same transaction, including bulk writes and `QuerySet.update()`. The central document uses the Django content type’s natural key, such as `customers.customer`, and a canonical object ID. This avoids reading or creating rows in `django_content_type` during searches and writes. [PostgreSQL trigger reference](https://www.postgresql.org/docs/15/sql-createtrigger.html)

The document table has a B-tree title key, a GIN search vector, and a trigram GIN index. A companion keyword table indexes normalized identifiers independently and supports both equality and prefix scans with a single B-tree pattern index. Normalization uses PostgreSQL lowercasing. The title and keyword keys store up to 512 characters, queries accept up to 511, and each declared field contributes up to 4,096 characters to the vector. The trigram text contains the first 16,384 characters of the combined fields.

Related-table triggers refresh roots that refer to the old or new related key, in the writing transaction. Writes to tables participating in these dependencies acquire the same exclusive transaction-level advisory lock. Updates acquire it only when the statement assigns a projected column, a foreign key in `dependencies`, or a key referenced by one. This serializes related writes and prevents a concurrent insert or repoint from missing a related update. These writes and maintenance use READ COMMITTED. Keep transactions short. If this write contention or the synchronous fan-out is significant, use the outbox, which needs neither.

Update triggers refresh only rows whose projected values changed, compared by their text representation. Writes to other columns, such as status or timestamp updates from `QuerySet.update()`, leave documents and keywords untouched. Keyword rows are updated by difference, so unchanged identifiers are not rewritten.

### Limits

For SQL indexes, use up to 32 fields on managed single-table models with integer, UUID, or bounded character primary keys. Forward dependencies require database constraints. Reverse or many-to-many paths, multi-table inheritance, direct writes to partitions, and trigger-disabled or `TRUNCATE` imports require explicit handling. Reconcile after an import, or rebuild if it may have changed existing documents. Trigger SQL resolves unqualified names using the database search path. Use the same trusted schema path for migrations, writes, reads, and maintenance.

## Python outbox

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

Source triggers deduplicate events per object and increment their revisions. A pending event hides any existing document until the new projection is published. A worker leases a batch of due events in one short statement: it notes each event's revision and makes it due again only after 60 seconds, in case the worker dies. It then reads the batch's objects with one query per model, renders each event without holding a lock on it, and publishes the documents together and removes their events in a short transaction, each only if its revision is still the one it rendered. A write during the render makes a new revision that is due at once; the worker discards its now outdated render, and the new revision is rendered again with the new data. Writes therefore never wait for a render. The event rows are locked only by the final statement of the publishing transaction, and only if no writer holds them at that moment.

Failures are retried with exponential backoff capped at an hour. Each failure is logged with its traceback on the `pgsnoop` logger; the event keeps only the exception type. Reconciliation leaves queued events and their backoff alone. If a worker crashes, its unpublished events become due again when their lease ends. A render that outlasts the lease may run twice, but only the current revision is ever published. Keep rendering local and free of side effects.

### Related changes

Writes to tables along `dependencies` do not look up the affected roots. When an update changes a related row, compared by its text representation, the trigger appends the row's referenced key and the dependency path to a separate queue: the value of the column the foreign key points to, which need not be the primary key. Writers only append to this queue, so they never wait for each other or for a worker, and no lock is taken. Inserting a related row needs no event: a root reaches a row only through a foreign key on the path, and writing that foreign key queues an event of its own. Deleting one queues its key, because deferred foreign key checks let the same transaction insert the key again.

Before rendering, a worker expands these changes with one SQL statement per path. The statement selects the roots that reach the changed keys in committed data, queues them as ordinary root events, and removes the expanded changes. Until then, affected documents keep their previous content; after expansion they are hidden until republished, like any pending document. A change that fans out to many roots costs the writer one queue row and the worker one statement plus the rendering. Writes to a table that is also a dependency of a trigger-mode index still take that index's lock.

Run the worker as described in [Background indexing](background-indexing.md), which also covers deployment, monitoring, and tests.

### Inputs outside the declared dependencies

For inputs outside the supported dependency declarations, capture affected root IDs with an explicit database trigger or call `pgsnoop.outbox.enqueue()` inside the same transaction and on the same connection as the source change. All mutation paths for such inputs must participate, including bulk and raw SQL writers.

```python
from django.db import transaction
from pgsnoop.outbox import enqueue

with transaction.atomic():
    tag.save()
    enqueue(Article, tag.articles.values_list("pk", flat=True))
```

`enqueue(model, object_ids, *, using="default")` takes a bounded set of IDs and writes them on the connection of `using`. Like the triggers, it notifies listening workers when the transaction commits.
