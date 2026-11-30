from dataclasses import dataclass
from typing import ClassVar, Protocol

from django.contrib.postgres.search import SearchQuery, SearchRank, TrigramWordSimilarity
from django.db.models import Exists, F, FloatField, Max, OuterRef, Q, QuerySet, Value
from django.db.models.expressions import Expression
from django.db.models.functions import Cast, Collate, Lower

from .fields import MAX_FIELD_BOOST
from .models import SearchDocument, SearchKeyword
from .types import SearchQueryInput, Tier


@dataclass(frozen=True, slots=True)
class Match:
    predicate: Q
    score: Expression


class SearchStrategy(Protocol):
    @property
    def tier(self) -> int: ...

    def match(
        self, query: SearchQueryInput, documents: QuerySet[SearchDocument], *, limit: int
    ) -> Match | None: ...


def normalized(text: str):
    return Collate(Lower(Value(text)), "C")


@dataclass(frozen=True, slots=True)
class IdentifierMatch:
    prefix: bool = False

    @property
    def tier(self) -> int:
        return Tier.IDENTIFIER_PREFIX if self.prefix else Tier.IDENTIFIER

    def match(self, query, documents, *, limit):
        lookup = "searchkeyword__value__startswith" if self.prefix else "searchkeyword__value"
        # Equality matches at most one keyword per document. A prefix can match several.
        boost = Max("searchkeyword__boost") if self.prefix else F("searchkeyword__boost")
        return Match(Q(**{lookup: normalized(query.text)}), Cast(boost, FloatField()))

    def _prefix_keywords(self, query, using):
        return SearchKeyword.objects.using(using).filter(value__startswith=normalized(query.text))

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
        lookup = "title_key__startswith" if self.prefix else "title_key"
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
class FuzzyMatch:
    min_length: int = 4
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


DEFAULT_STRATEGIES = (
    IdentifierMatch(),
    IdentifierMatch(prefix=True),
    TitleMatch(),
    TitleMatch(prefix=True),
    FullTextMatch(),
    FuzzyMatch(),
)
