# Providers and semantic search

## Providers

Register an object implementing the typed `SearchProvider` interface with `search.register_provider(provider)`. Give it a unique `key`, a ranking `tier`, and a `deferred` flag. Its `search(query, context, *, limit)` method yields unique authorized `ProviderHit` records in descending score order with stable key ordering for ties. The provider owns its permission check and must apply it before taking its limit. Providers can supply a group, URL, and metadata.

```python
from pgsnoop import ProviderHit, Tier, search


class HelpPages:
    key = "help"
    tier = Tier.TITLE_PREFIX
    deferred = False

    def search(self, query, context, *, limit):
        pages = [page for page in HELP_PAGES if page.visible_to(context) and page.matches(query)]
        for page in pages[:limit]:
            yield ProviderHit(key=page.slug, title=page.title, url=page.url, score=page.score(query))


search.register_provider(HelpPages())
```

A `ProviderHit` has `key`, `title`, `description`, `url`, `group`, `score`, and `metadata`. A hit without a `group` uses the provider's `key`. Provider hits share the result list with model hits and are ranked with them within the provider's tier.

Local page and action providers can run inline. External or AI providers should set `deferred = True` and be called explicitly through `search.search_deferred()` from a separate request or job. Regular search never calls deferred providers. A `models=` selection excludes inline providers by default. Pass `include_providers=True` to include them.

```python
answers = search.search_deferred(query="container freight", context=context, limit=5)
```

[Async search](async.md#policies-and-providers) describes async providers, error handling and `asearch_deferred()`.

## Semantic search

For optional semantic search, install `pip install '.[vector]'`, make the PostgreSQL pgvector extension available on the server, add `"pgsnoop.vector"` to `INSTALLED_APPS`, and run its migrations. The optional app stores 384-dimensional cosine embeddings with an HNSW index. Generate vectors outside the search request. Use `pgsnoop.vector.strategies.store_embedding(document_id, revision, vector)` to publish an embedding for its current document revision. Derive embeddings only from content visible to everyone authorized for the document.

```python
from pgsnoop.strategies import DEFAULT_STRATEGIES
from pgsnoop.vector.strategies import SemanticMatch

results = search.search(
    query="container freight",
    context=SearchContext(request=request),
    strategies=(*DEFAULT_STRATEGIES, SemanticMatch()),
    embedding=query_vector,
)
```

Semantic matches use the same authorization and pending-event predicates and ignore embeddings from older revisions. HNSW retrieval is approximate. Highly selective policies can reduce recall. PostgreSQL may choose an exact scan when the filtered set is small. [pgvector filtering documentation](https://github.com/pgvector/pgvector#filtering)

`store_embedding()` returns `False` without storing anything when the document no longer has the given revision.
