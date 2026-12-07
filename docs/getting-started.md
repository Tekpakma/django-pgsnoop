# Getting started

## Requirements

- Python 3.11 to 3.14
- Django 5.2 to 6.1
- PostgreSQL 14 or newer (15 or newer with Django 6), with the `pg_trgm` extension available and a UTF-8 database encoding
- psycopg 3

[Supported versions](stability.md#supported-versions) explains how these versions change during 1.x.

## Install

Install `django-pgsnoop` from your package index, or `pip install .` from a checkout. Optional extras:

| Extra | Adds |
| --- | --- |
| `strawberry` | Strawberry GraphQL fields, see [GraphQL](graphql.md). |
| `vector` | pgvector support for semantic search, see [Providers and semantic search](providers.md#semantic-search). |
| `otel` | OpenTelemetry spans for searches, see [Observability](observability.md). |
| `async` | Nothing. Native async search needs no extra packages; the extra is kept for compatibility. |
| `test` | Packages for the repository's own test suite, see [Testing](testing.md). |

For example, `pip install 'django-pgsnoop[strawberry]'`.

Add `"django.contrib.postgres"` and `"pgsnoop"` to `INSTALLED_APPS`.

```python
INSTALLED_APPS = [
    # ...
    "django.contrib.postgres",
    "pgsnoop",
]
```

## Register an index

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

[Indexing](indexing.md) describes fields, dependencies and synchronization. [Authorization](authorization.md) describes `scope_queryset()`.

## Install the triggers

Generate the synchronization migrations, review them, and apply them. Then build the index for rows that existed before the triggers.

```sh
python manage.py pgsnoop_makemigrations
python manage.py migrate
python manage.py pgsnoop_rebuild customers.Customer
```

[Operations](operations.md) covers the generated migrations, deployment checks and maintenance commands.

## Search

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

[Search](search.md) explains the arguments, ranking and completion status. [Async search](async.md) covers `asearch()` for ASGI views and async GraphQL resolvers.
