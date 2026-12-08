# Authorization

Search applies live Django queryset permissions before ranking and limiting results. Each index defines who may see its objects with `scope_queryset()`. Indexes with [access keys](#access-keys) rank by indexed keys and confirm the final page against the same live permissions.

## Policies

`scope_queryset()` defaults to an empty queryset. Return a lazy queryset for the registered model on the supplied alias. Search compiles it into an SQL existence or membership predicate. Access changes take effect on subsequent searches without rewriting documents. Search uses the current statement snapshot on the primary and can see the caller’s writes when it uses the same connection. Separate connections see committed writes.

```python
@search.register(Customer)
class CustomerSearch(SearchIndex[Customer]):
    title = TextField("name")

    def scope_queryset(self, queryset, context):
        if context.request is None:
            return queryset.none()
        return CustomerAccessPolicy.scope_queryset(context.request, queryset)
```

`SearchContext` carries the `request` and a mapping of `attributes`, such as the user or tenant, to the policy. Start with a trusted authenticated user and tenant.

Async search calls `ascope_queryset()`, see [Async search](async.md#policies-and-providers).

## Starting manager

The queryset a policy receives starts from the model's default manager, so a manager that hides soft-deleted or other tenants' rows hides them in search, lookups, and hydration too. Set `manager = "all_objects"` on the index to start from another manager, for example one that includes archived rows for an audit search. Indexing always covers every row of the table.

```python
@search.register(Contract)
class ContractAuditSearch(SearchIndex[Contract]):
    manager = "all_objects"
    title = TextField("number")
```

## Set-sensitive querysets

Policies and filters with window calculations, grouping, slices, `DISTINCT ON`, or set operations are evaluated before search selects their primary keys. So are selected annotations other than Django's scalar expressions, such as a plain `Func` or `RawSQL` that could return a set; annotations like `Exists`, `Subquery`, `Case`, or `Lower` keep the faster correlated check. Keep the model's primary key in the projection for these querysets. Every arm of a combined queryset must use the same model and select its primary key in the same position. An unsupported projection raises `ImproperlyConfigured` before results can be returned.

## Access keys

Search embeds every requested model's compiled policy in each tier statement. When many models reach their owner through several joins, for example "the object's group is one of the user's groups" through two to four foreign keys, compiling those policies in Python and planning the statements in PostgreSQL can cost more than running them, and the cost grows with the number of models and joins, not with the data.

An index can instead store **access keys** in each document and say which keys a request may see. Search then authorizes with one array comparison on a GIN index and confirms the final page against the live policy:

```python
from django.db.models import Q
from pgsnoop import AccessKey, SearchIndex, TextField, search


@search.register(IPAddress)
class IPAddressSearch(SearchIndex[IPAddress]):
    dependencies = ("server__stack", "subnet__network")
    title = TextField("address")
    # Keys "group:<id>" from either path, and "stack:<id>" for narrowing.
    group = AccessKey("server__stack__group_id", "subnet__network__group_id")
    stack = AccessKey("server__stack_id")

    def scope_queryset(self, queryset, context):
        groups = context.attributes["groups"]  # None for administrators
        if groups is None:
            return queryset
        return queryset.filter(
            Q(server__stack__group__in=groups) | Q(subnet__network__group__in=groups)
        )

    def access_keys(self, context):
        groups = context.attributes["groups"]
        return None if groups is None else {self.group.key(pk) for pk in groups}

    def required_access_keys(self, context):
        stack = context.attributes.get("stack")
        return () if stack is None else {self.stack.key(stack)}
```

- **Declaring keys.** `AccessKey(*sources, namespace=None)` takes integer, UUID or character columns of the model or of a path through `dependencies`, like `TextField` sources. Each non-null value becomes the key `"<namespace>:<value>"`; the namespace defaults to the attribute name, and several sources fill the same namespace. One index may declare several namespaces, up to 16 sources in all. Build keys with the declared field, such as `self.group.key(12) == "group:12"`. Trigger indexes compute the keys in their SQL and update them in the writing transaction when a declared related row changes or is repointed; outbox workers compute them from the same declarations when they render, independently of `render()`.
- **Allowed keys.** `access_keys(context)` returns the keys the request may see for this index. A document matches when it carries at least one of them. `None` matches every document of the index, for example for administrators. An empty collection skips the model without a database query and without calling `scope_queryset()`. Async search calls `aaccess_keys()`, which calls `access_keys()` by default. An index that declares keys must override `access_keys()`.
- **Narrowing.** `required_access_keys(context)` returns keys a document must all carry, for example a group or stack the user chose in the interface. Narrowing reads the stored keys, so in outbox mode it lags like other indexed values. It is not an authorization rule and must not query the database.
- **Search.** Every tier statement filters these models with `access_keys && allowed` and `access_keys @> required` instead of the compiled policy. Querysets in `filters=` are still compiled into the statements as before, and documents with pending outbox events stay hidden. Indexes without keys are searched exactly as before, also in the same search.

### Live verification

Keys only make search faster; visibility is always confirmed live. Stored keys can lag behind the source data: an outbox document keeps its old keys until a worker renders it again, and a key cannot express every policy rule. Before the response is returned, one statement checks the page's results of keyed indexes against `scope_queryset()` by primary key, as hydration does, and drops every result the live policy denies.

- Each tier fetches five rows beyond the page, so a denied result is normally replaced by the next one in rank order.
- If more results are denied than the spares can replace and a full page becomes shorter, `SearchResponse.complete` is false: results ranked below the page may be missing. A page that was not full lost nothing, because every match was already fetched, and stays complete.
- The verification also runs after the time budget is spent, with a 20 ms timeout of its own. If it fails or is cancelled, the keyed results are dropped and the response is incomplete. A search that is cancelled or fails before verification never returns unverified results.
- `SearchStats.denied` counts the dropped results, see [Observability](observability.md).

The keys can therefore hide an object but never reveal one: an object moved out of a user's groups disappears at once, and an object moved into them appears when its document is rendered again, at once in trigger mode and after the worker in outbox mode. Keep the keys close to the policy; a key that allows much more than the policy only shortens pages. `lookup()`, favourites and hydration read the live policy without keys.

### Introducing keys

Adding, removing or renaming keys changes the stored projection. Bump `schema_version`, regenerate the trigger migrations with `pgsnoop_makemigrations`, migrate, and rebuild the index, see [Changing an index](operations.md#changing-an-index). Until a document is rebuilt, search omits it like any document of an older schema version.

## What the index may contain

Every projected title, description, keyword, and metadata value must be visible to anyone allowed to see the source object. When a related field has its own visibility rules, enforce those rules in the root policy or leave that field out of the index. Keep `SearchDocument`, `SearchKeyword`, and `OutboxEvent` on the operator side of your application. Build search suggestions through the same authorized search API.

Providers enforce their own permission checks, see [Providers](providers.md). [SECURITY.md](https://github.com/Tekpakma/django-pgsnoop/blob/main/SECURITY.md) summarizes the security model, and the [technical README](https://github.com/Tekpakma/django-pgsnoop/blob/main/TECHNICAL.md#security-boundaries) describes the security boundaries in detail.
