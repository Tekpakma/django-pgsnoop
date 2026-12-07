# Security policy

## Reporting a vulnerability

Report suspected vulnerabilities privately. Do not open a public issue, merge request, or pull request for them.

- **With access to the internal GitLab mirror:** open a confidential issue in https://gitlab.devops.telekom.de/saphybridcloud/cosmos-packages/django-pgsnoop. Mark the issue as confidential when you create it.
- **Everyone else:** open a private security advisory on GitHub, https://github.com/Tekpakma/django-pgsnoop/security/advisories/new.

Include the affected version, your Django, PostgreSQL and Python versions, a description of the impact, and steps or a minimal index and policy that reproduce the problem. Leave out real personal or customer data.

The maintainers confirm receipt and coordinate the fix and its disclosure with you.

## Supported versions

Security fixes are released for the latest minor release of 1.x. Upgrade to the latest 1.x release to receive them. [docs/stability.md](docs/stability.md) describes what a minor release may change.

| Version | Security fixes |
| --- | --- |
| Latest 1.x minor release | Yes |
| Earlier 1.x minor releases | No, upgrade to the latest 1.x |
| 0.x | No |

## Security model

django-pgsnoop enforces the access policies that the application defines. It does not decide who may see what.

- **Authorization before ranking and limits.** Each index's `scope_queryset()` (or `ascope_queryset()`) is compiled into the search SQL. Ranking, scores, limits, deduplication, lookups by reference, and hydration only see objects the policy allows. Access changes take effect on the next search without reindexing.
- **Policies fail closed.** An index without `scope_queryset()` returns no rows. A policy projection that search cannot evaluate safely raises `ImproperlyConfigured` before results are returned. A timeout during policy setup returns an incomplete search response or raises `LookupTimeout`; it never widens the result set.
- **Projected values are visible to everyone allowed to see the object.** A policy grants visibility to the whole result: title, description, keywords, and metadata. Index only fields that every allowed user may see, or enforce stricter rules for a related field in the root policy. Derive embeddings only from such content.
- **Providers check their own access.** A provider must apply its permission check before it takes its limit. Deferred providers, such as AI answers, run only when called explicitly.
- **The index tables are operator-side.** `SearchDocument`, `SearchKeyword`, `OutboxEvent`, and `SearchEmbedding` contain denormalized private data. Do not expose them through admin views, APIs, or reports, and give the database access and backups the same protection as the source tables. Build suggestions through the authorized search API.
- **Use the primary.** Search and lookups must read live policy data on the primary database, or on an alias with equivalent visibility. Read replicas can lag permission revocations.
- **Timeouts and budgets.** Search runs under a database time budget (`timeout_ms`, 100 ms by default) and reference lookups under `PGSNOOP_LOOKUP_TIMEOUT_MS`. Query length and result limits are bounded (`max_query_length`, `max_limit`). Request overhead, connection acquisition outside search, and provider work need their own limits.
- **No secrets in stored metadata.** `StoredField` values and `RenderedDocument` metadata are returned to every user allowed to see the object. Never store tokens, credentials, or other secrets there.
- **Trusted schema path.** Trigger SQL resolves unqualified names through the PostgreSQL search path. Use the same trusted schema path for migrations, writes, reads, and maintenance.

The [technical README](TECHNICAL.md#security-boundaries) describes the security boundaries in more detail.
