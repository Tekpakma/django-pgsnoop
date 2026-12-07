# Authorization

Search applies live Django queryset permissions before ranking and limiting results. Each index defines who may see its objects with `scope_queryset()`.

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

## What the index may contain

Every projected title, description, keyword, and metadata value must be visible to anyone allowed to see the source object. When a related field has its own visibility rules, enforce those rules in the root policy or leave that field out of the index. Keep `SearchDocument`, `SearchKeyword`, and `OutboxEvent` on the operator side of your application. Build search suggestions through the same authorized search API.

Providers enforce their own permission checks, see [Providers](providers.md). [SECURITY.md](https://github.com/Tekpakma/django-pgsnoop/blob/main/SECURITY.md) summarizes the security model, and the [technical README](https://github.com/Tekpakma/django-pgsnoop/blob/main/TECHNICAL.md#security-boundaries) describes the security boundaries in detail.
