# django-pgsnoop

Unified search for Django models, pages, and actions using PostgreSQL. Search applies live Django queryset permissions before ranking and limiting results. Index updates run in the source transaction or are captured in a PostgreSQL outbox for Python processing.

- **Authorization before ranking.** Each index's policy is a Django queryset, compiled into the search SQL, so limits and scores only see what the user may see. Access changes take effect on the next search. Indexes whose policies join many tables can store access keys instead, so search filters on one indexed column and confirms the final page against the live policy.
- **One ranked list across models.** Exact and prefix identifiers, titles, weighted full text and trigram typo matching, in strict tiers, plus page, action and AI providers.
- **Consistent index.** PostgreSQL statement triggers capture every write, including bulk writes and raw SQL. They either update the index in the same transaction, or queue the change in a PostgreSQL outbox that a worker renders after commit, so writes do no indexing work.
- **Bounded latency.** A database time budget per search, with a completion flag when the budget runs out.
- **Sync and async.** `search()` for Django views, native psycopg async search for ASGI views, and Strawberry GraphQL fields.

## Install

Requires Python 3.11+, Django 5.2 to 6.1, PostgreSQL 14+ (15+ with Django 6) with a UTF-8 database encoding, and psycopg 3. Install `django-pgsnoop`, with extras such as `django-pgsnoop[strawberry,otel]`, from your package index, or `pip install .` from this checkout.

| Extra | Adds |
| --- | --- |
| `strawberry` | Strawberry GraphQL fields. |
| `vector` | pgvector semantic search. |
| `otel` | OpenTelemetry spans for searches. |
| `async` | Nothing; native async search needs no extra packages. Kept for compatibility. |

Add `"django.contrib.postgres"` and `"pgsnoop"` to `INSTALLED_APPS`.

## Quick start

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

Search through the public registry.

```python
from pgsnoop import SearchContext, search

results = search.search(
    query="CP-1234",
    context=SearchContext(request=request),
    models=[Customer, Contract],
    limit=20,
)

payload = {"results": [result.as_dict() for result in results]}
```

To try a command palette on 150,000 generated records, run `./demo/run.sh` from this checkout, see [Demo](docs/demo.md).

## Documentation

The full documentation with the API reference is published at <https://tekpakma.github.io/django-pgsnoop/>. The pages:

- [Getting started](docs/getting-started.md)
- [Authorization](docs/authorization.md): policies, managers, access keys, what the index may contain
- [Indexing](docs/indexing.md): fields, dependencies, stored fields, SQL triggers, Python outbox
- [Search](docs/search.md): arguments, completion status, lookup by reference, ranking tiers, strategies, options
- [Providers and semantic search](docs/providers.md)
- [Async search](docs/async.md): native mode, connection pools, thread mode for tests, uvloop
- [GraphQL](docs/graphql.md): Strawberry fields
- [Favourites](docs/favorites.md): saved objects per user, listed with current data
- [Operations](docs/operations.md): trigger migrations, deployment checks, workers, reconcile and rebuild, upgrades
- [Background indexing](docs/background-indexing.md): trigger vs outbox mode, running and deploying the worker, monitoring
- [Observability](docs/observability.md): search metrics and OpenTelemetry spans
- [Performance](docs/performance.md): time budget, settings, measured results
- [Testing and benchmarks](docs/testing.md)
- [Demo](docs/demo.md): the command palette
- [Stability policy](docs/stability.md): what SemVer covers in 1.x, supported versions
- [API reference](docs/reference/index.md), generated from docstrings; build it with `mkdocs build`, see below
- [Technical README](TECHNICAL.md): request flow, indexing, security boundaries, and performance verification
- [Changelog](CHANGELOG.md), including upgrade notes
- [Security policy](SECURITY.md)

To build the site locally:

```sh
uvx --with mkdocs-material --with "mkdocstrings[python]" mkdocs build --strict
```

## License

MIT, see [LICENSE](LICENSE).
