from dataclasses import dataclass
from typing import ClassVar, Protocol

from django.contrib.postgres.search import SearchQuery, SearchRank, TrigramWordSimilarity
from django.db.models import Exists, F, FloatField, Max, OuterRef, Q, QuerySet, Value
from django.db.models.expressions import BaseExpression
from django.db.models.functions import Cast, Collate, Lower

from .fields import MAX_FIELD_BOOST
from .models import SearchDocument, SearchKeyword
from .types import SearchQueryInput, Tier


@dataclass(frozen=True, slots=True)
class Match:
    predicate: Q
    score: BaseExpression


class SearchStrategy(Protocol):
    """A ranking strategy: `match()` returns a predicate and score for the documents of one
    tier, or None when it does not apply to the query.

    A strategy may also define `statement_cache_key(query)` to let search reuse the compiled
    SQL of its statements, see the statement cache in the search documentation.
    """

    @property
    def tier(self) -> int: ...

    def match(
        self, query: SearchQueryInput, documents: QuerySet[SearchDocument], *, limit: int
    ) -> Match | None: ...


def normalized(text: str):
    return Collate(Lower(Value(text)), "C")


class _PrefixSearchQuery(SearchQuery):
    # PostgreSQL quotes the plain query's lexemes before we mark the final one as a prefix.
    template = "(NULLIF(%(function)s(%(expressions)s)::text, '') || ':*')::tsquery"


@dataclass(frozen=True, slots=True)
class IdentifierMatch:
    prefix: bool = False
    stop_on_unique: bool = False

    def __post_init__(self):
        if self.prefix and self.stop_on_unique:
            raise ValueError("Only exact identifier matching can stop on a unique result.")

    @property
    def tier(self) -> int:
        return Tier.IDENTIFIER_PREFIX if self.prefix else Tier.IDENTIFIER

    def match(self, query, documents, *, limit):
        lookup = "searchkeyword__value__pgsnoop_prefix" if self.prefix else "searchkeyword__value"
        # Equality matches at most one keyword per document. A prefix can match several.
        boost = Max("searchkeyword__boost") if self.prefix else F("searchkeyword__boost")
        return Match(Q(**{lookup: normalized(query.text)}), Cast(boost, FloatField()))

    def _prefix_keywords(self, query, using):
        return SearchKeyword.objects.using(using).filter(
            value__pgsnoop_prefix=normalized(query.text)
        )

    def _highest_boost_match(self, keywords):
        strongest = keywords.filter(document_id=OuterRef("pk"), boost=MAX_FIELD_BOOST)
        return Match(Q(Exists(strongest)), Value(float(MAX_FIELD_BOOST)))


@dataclass(frozen=True, slots=True)
class TitleMatch:
    prefix: bool = False

    @property
    def tier(self) -> int:
        return Tier.TITLE_PREFIX if self.prefix else Tier.TITLE

    def match(self, query, documents, *, limit):
        lookup = "title_key__pgsnoop_prefix" if self.prefix else "title_key"
        return Match(Q(**{lookup: normalized(query.text)}), Value(0.0))


@dataclass(frozen=True, slots=True)
class FullTextMatch:
    weights: tuple[float, float, float, float] = (0.1, 0.2, 0.4, 1.0)
    tier: ClassVar[int] = Tier.FULL_TEXT

    def __post_init__(self):
        if len(self.weights) != 4 or any(not 0 <= weight <= 1 for weight in self.weights):
            raise ValueError("Full-text rank weights are four values between 0 and 1.")

    def match(self, query, documents, *, limit):
        tsquery = SearchQuery(query.text, config="pg_catalog.simple", search_type="plain")
        return Match(
            Q(vector=tsquery), SearchRank(F("vector"), tsquery, weights=list(self.weights))
        )


@dataclass(frozen=True, slots=True)
class FullTextPrefixMatch:
    """Expand the final word for search-as-you-type on the existing search vector."""

    min_length: int = 2
    fallback_only: bool = False
    tier: ClassVar[int] = Tier.FULL_TEXT_PREFIX

    def __post_init__(self):
        if type(self.min_length) is not int or self.min_length < 2:
            raise ValueError("Full-text prefixes require a minimum length of at least two.")

    def match(self, query, documents, *, limit):
        parts = query.text.rsplit(maxsplit=1)
        last_word = parts[-1] if parts else ""
        if len(last_word) < self.min_length or not last_word.isalpha():
            return None
        tsquery = _PrefixSearchQuery(query.text, config="pg_catalog.simple", search_type="plain")
        return Match(Q(vector=tsquery), Value(0.0))


@dataclass(frozen=True, slots=True)
class FuzzyMatch:
    min_length: int = 4
    whole_word_fallback: bool = True
    fallback_only: bool = False
    tier: ClassVar[int] = Tier.FUZZY

    def __post_init__(self):
        if self.min_length < 1:
            raise ValueError("Fuzzy matching requires a positive minimum length.")

    def match(self, query, documents, *, limit):
        if sum(character.isalnum() for character in query.text) < self.min_length:
            return None
        return Match(
            Q(searchable_text__trigram_word_similar=query.text),
            TrigramWordSimilarity(query.text, "searchable_text"),
        )

    def _whole_word_match(self, query):
        # A long name with an internal substitution can miss the normal word threshold.
        if self.whole_word_fallback and len(query.text) >= 7 and query.text.isalpha():
            return Match(
                Q(searchable_text__trigram_strict_word_similar=query.text),
                TrigramWordSimilarity(query.text, "searchable_text"),
            )
        return None


DEFAULT_STRATEGIES = (
    IdentifierMatch(),
    IdentifierMatch(prefix=True),
    TitleMatch(),
    TitleMatch(prefix=True),
    FullTextMatch(),
    FuzzyMatch(),
)
