# Search

## Searching

Search through the public registry, `pgsnoop.search`.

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

| Argument | Default | Meaning |
| --- | --- | --- |
| `query` | | The search text, up to `max_query_length` characters. |
| `context` | | A `SearchContext` with the `request` and request-scoped `attributes` passed to policies. |
| `models` | all registered | Limits the search to the selected registrations. |
| `filters` | `None` | Model querysets intersected with the access policy. |
| `limit` | `20` | Number of results, up to `max_limit`. |
| `using` | `PGSNOOP_SEARCH_ALIAS` | Database alias, see [Performance](performance.md#settings). |
| `options` | `PGSNOOP_OPTIONS` | A `SearchOptions` that overrides the defaults for this call. |
| `strategies` | `DEFAULT_STRATEGIES` | The ranking strategies, see [Strategies](#strategies). |
| `include_providers` | see [Providers](providers.md) | Whether inline providers run. |
| `hydrate` | `False` | Whether to load model instances. |
| `embedding` | `None` | Query vector for [semantic search](providers.md#semantic-search). |

`models` limits the search to the selected registrations. `filters` intersects model querysets with the existing access policy. With `hydrate=True`, search fetches instances in one query per represented model and applies the policy and filter again. `as_dict()` serializes the public result fields without walking the instance.

### Results

Each `SearchResult` has `object_id`, `title`, `description`, `group`, `tier`, `score`, `metadata`, `model`, `provider`, `url`, and, with `hydrate=True`, `instance`. `as_dict()` returns the same fields except `instance`, with `model` as the lowercase model label, such as `customers.customer`.

### Completion status

Use `search.search_response(...)` or `await search.asearch_response(...)` with the same arguments when the UI needs completion information. The `SearchResponse` exposes `.results` and `.complete`. If a deadline interrupted ranking, including supplemental fuzzy matching, `.complete` is false and `.results` contains the results available so far. A timeout during permission-query setup also returns an incomplete response. A completed search with an empty result list found no matches in the requested scope.

```python
response = search.search_response(query="intermodal freight", context=context)
if not response.complete:
    ...  # More results may exist.
```

## Lookup by reference

`search.lookup(references=[("customers.customer", 42), (Contract, contract_id)], context=...)` and `await search.alookup(...)` return indexed objects by reference, in the given order, with their current title and metadata, for example to show a user's saved favourites. They apply the same access policies and leave out references the user may no longer see or whose objects were deleted. Up to 200 references per call.

Reference lookups use a PostgreSQL statement timeout of 100 ms by default. Set `PGSNOOP_LOOKUP_TIMEOUT_MS` in Django settings to override it. The library respects a stricter pre-existing statement timeout and raises `LookupTimeout` if PostgreSQL cancels the lookup or a query in its policy setup.

## Ranking

The default tiers are exact identifier, identifier prefix, exact title, title prefix, full text, and trigram word similarity. A tier sorts by descending score, descending model `priority`, then ascending model label and object ID. Search deduplicates results and skips lower tiers when the authorized results fill the limit. For short identifier prefixes, a bounded keyword probe lets search stop early when authorized matches at the maximum boost fill the page.

The `Tier` values order the tiers:

| Tier | Value | Strategy |
| --- | ---: | --- |
| `IDENTIFIER` | 10 | `IdentifierMatch()` |
| `IDENTIFIER_PREFIX` | 20 | `IdentifierMatch(prefix=True)` |
| `TITLE` | 30 | `TitleMatch()` |
| `TITLE_PREFIX` | 40 | `TitleMatch(prefix=True)` |
| `FULL_TEXT` | 50 | `FullTextMatch()` |
| `FULL_TEXT_PREFIX` | 55 | `FullTextPrefixMatch()`, optional |
| `FUZZY` | 60 | `FuzzyMatch()` |
| `SEMANTIC` | 70 | `SemanticMatch()`, optional |

Identifiers keep their individual boosts. Full-text field boosts from 1 to 10 map to PostgreSQL weights D (1–2), C (3–4), B (5–7), and A (8–10). The full-text strategy uses PostgreSQL’s `simple` configuration and lets you supply a different set of rank weights in D-to-A order. Trigram matching skips queries with fewer than four alphanumeric characters by default and uses the connection’s `pg_trgm.word_similarity_threshold`. If search finds no authorized model hit, single alphabetic words of at least seven letters can fall back to PostgreSQL's whole-word similarity threshold. Set `FuzzyMatch(whole_word_fallback=False)` to disable this fallback. [PostgreSQL trigram thresholds](https://www.postgresql.org/docs/15/pgtrgm.html#PGTRGM-GUC)

### Supplemental fuzzy matching

When an earlier tier finds an authorized model result, the built-in fuzzy stage gets up to 20 ms to find additional results. If it times out, search keeps completed tiers and can continue to later strategies or hydration within the remaining budget. When fuzzy matching is the first source of model results, it uses the usual search budget. Set `fuzzy_supplement_timeout_ms` in `SearchOptions` or `PGSNOOP_OPTIONS` to tune the cap. Use `None` to give supplemental fuzzy matching the usual budget as well.

### Small authorized scopes

For multi-model, multiword searches with a final word of at least five characters and no earlier model hits, the built-in text and fuzzy tiers can start with the live authorization querysets. If they yield at most 128 source rows, PostgreSQL scores the corresponding documents by key. Larger scopes use the indexed text query, as do set-sensitive, distinct, and locking policies. The authorization check and ranking run in the same statement and share the search budget.

## Strategies

`pgsnoop.strategies` exposes the built-in strategies and `DEFAULT_STRATEGIES`. Pass a sequence through `strategies=` to change the set. Custom strategies implement `SearchStrategy.match()` and return a `Match` with a Django predicate and numeric score expression. The engine intersects that predicate with the authorized documents.

```python
from django.db.models import Q, Value
from pgsnoop.strategies import DEFAULT_STRATEGIES, Match


class ExactDescriptionMatch:
    tier = 45

    def match(self, query, documents, *, limit):
        return Match(Q(description__iexact=query.text), Value(0.0))


results = search.search(
    query="Quarterly report",
    context=context,
    strategies=(*DEFAULT_STRATEGIES, ExactDescriptionMatch()),
)
```

`match()` receives the query, whose `text` attribute holds the search text, the candidate document queryset, and the requested limit. Return `None` when the strategy does not apply to the query.

### Statement cache

Search caches the compiled SQL of the built-in strategies' statements, see [Performance](performance.md#statement-cache). A custom strategy's statements are compiled for every search unless it defines `statement_cache_key(query)`. Return a hashable value that, together with the strategy's class, determines the SQL that `match()` produces for this query, or `None` to compile this query's statements. Search then reuses the SQL for other queries with the same key and binds their text. Opt in only if all of the following hold:

- `match()` takes request values only from `query.text` and passes the text unchanged into Django, as in `Value(query.text)` or `Q(description__iexact=query.text)`. A value derived from it, such as `query.text.lower()`, would be cached with the first query's value. Search compiles statements again whose parameters or SQL contain the text, as `icontains` patterns do, but it cannot detect every derived value.
- Everything else that changes the SQL, such as the strategy's configuration or the number of words, is part of the returned key. The limit is part of the cache key already.
- The SQL does not embed the `documents` queryset. Search detects this and compiles such statements every time.

```python
@dataclass(frozen=True)
class ExactDescriptionMatch:
    tier: int = 45

    def match(self, query, documents, *, limit):
        return Match(Q(description__iexact=query.text), Value(0.0))

    def statement_cache_key(self, query):
        return ()  # The SQL is the same for every query.
```

### Command palettes

For a command palette, use `IdentifierMatch(stop_on_unique=True)` in place of the exact identifier strategy when the application recognizes a complete identifier. If the exact tier yields one authorized model hit and would otherwise continue, search returns it without running lower tiers, including providers in those tiers. Zero or multiple authorized exact hits continue through the remaining strategies. Use `IdentifierMatch(prefix=True)` for a declared identifier prefix. `FuzzyMatch(fallback_only=True)` spends time on typo recovery only when earlier tiers found no authorized model hit.

### Typeahead

For typeahead, add `FullTextPrefixMatch()` to `DEFAULT_STRATEGIES` in `strategies=`. It matches the final alphabetic word as a prefix once it has at least two letters. Earlier words are matched as whole terms. It uses the existing search vector and ranks after weighted whole-word full-text matches and before fuzzy matches, so a partly typed word such as `regional distrib` is answered from the GIN index before the more expensive trigram stage. A bounded scan in result order can settle dense prefixes. Sparse prefixes use candidate retrieval through the search vector and keep the same model priority and object ID tie order. When search already returns a final-word completion shorter than the minimum fuzzy length, it skips the supplemental fuzzy pass. The extra tier costs one statement for every search that reaches it without a full page. `FullTextPrefixMatch(fallback_only=True)` runs it only when earlier tiers found no authorized model hit, which keeps the gain for partly typed words and skips the statement after identifier, title, and whole-word hits.

```python
from pgsnoop.strategies import DEFAULT_STRATEGIES, FullTextPrefixMatch

results = search.search(
    query="terminal osl",
    context=context,
    strategies=(*DEFAULT_STRATEGIES, FullTextPrefixMatch()),
)
```

## Options

`SearchOptions` and the `PGSNOOP_OPTIONS` setting accept the same keys. [Performance](performance.md) explains the time budget.

| Option | Default | Meaning |
| --- | --- | --- |
| `max_limit` | `100` | Largest accepted `limit`. |
| `max_query_length` | `256` | Longest accepted query, at most 511 characters. |
| `timeout_ms` | `100` | Database query budget per search. |
| `work_mem_kb` | `None` | Transaction-local PostgreSQL `work_mem`, at least 64. |
| `jit` | `None` | Transaction-local PostgreSQL `jit` setting. |
| `fuzzy_supplement_timeout_ms` | `20` | Cap for supplemental fuzzy matching; `None` uses the usual budget. |

```python
from pgsnoop import SearchOptions

results = search.search(query="CP-1234", context=context, options=SearchOptions(timeout_ms=50))
```
