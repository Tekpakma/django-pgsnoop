# django-pgsnoop

Unified search for Django models, pages, and actions using PostgreSQL. Search applies live Django queryset permissions before ranking and limiting results. Index updates run in the source transaction or are captured in a PostgreSQL outbox for Python processing.

## Contents

| Page | Covers |
| --- | --- |
| [Getting started](getting-started.md) | Requirements, installation and extras, a first index and search. |
| [Authorization](authorization.md) | Policies, the starting manager, set-sensitive querysets, what the index may contain. |
| [Indexing](indexing.md) | Fields, dependencies, stored fields and metadata, SQL triggers, the Python outbox. |
| [Search](search.md) | Search arguments, results, completion status, lookup by reference, ranking tiers, strategies, options. |
| [Providers and semantic search](providers.md) | Inline and deferred providers, pgvector semantic search. |
| [Async search](async.md) | Native mode, connection pools, thread mode, uvloop and Trio, async policies and providers. |
| [GraphQL](graphql.md) | Strawberry fields. |
| [Favourites](favorites.md) | Saved objects per user, listed with current data while visible. |
| [Operations](operations.md) | Trigger migrations, deployment checks, workers, reconcile and rebuild, upgrades, command reference. |
| [Background indexing](background-indexing.md) | Trigger and outbox mode, running and deploying the worker, monitoring, failures, tests. |
| [Observability](observability.md) | The search metrics signal and OpenTelemetry spans. |
| [Performance](performance.md) | Time budget, settings, measured results. |
| [Testing and benchmarks](testing.md) | Integration tests, command palette and Wagtail tests, benchmarks. |
| [Demo](demo.md) | The command palette demo. |
| [Stability](stability.md) | What SemVer covers in 1.x, deprecations, supported versions. |
| [API reference](reference/index.md) | Generated from docstrings. |

The [technical README](https://github.com/Tekpakma/django-pgsnoop/blob/main/TECHNICAL.md) covers the request flow, indexing, security boundaries, and performance verification. [SECURITY.md](https://github.com/Tekpakma/django-pgsnoop/blob/main/SECURITY.md) describes how to report a vulnerability, and the [changelog](https://github.com/Tekpakma/django-pgsnoop/blob/main/CHANGELOG.md) lists changes and upgrade notes.
