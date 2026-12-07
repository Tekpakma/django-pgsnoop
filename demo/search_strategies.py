import re
from collections.abc import Sequence
from dataclasses import replace

from pgsnoop.strategies import FullTextPrefixMatch, FuzzyMatch, IdentifierMatch, SearchStrategy

COMPLETE_IDENTIFIER = re.compile(r"CP-[0-9]{4}(?:-[A-Z])?|CO-[0-9]{4}", re.IGNORECASE | re.ASCII)
IDENTIFIER_PREFIX = re.compile(r"(?:CP|CO)-[0-9]{0,3}|CP-[0-9]{4}-", re.IGNORECASE | re.ASCII)
PREFIX_MATCH = IdentifierMatch(prefix=True)
WORD_PREFIX = FullTextPrefixMatch()


def palette_strategies(
    query: str, strategies: Sequence[SearchStrategy]
) -> tuple[SearchStrategy, ...]:
    query = query.strip()
    if IDENTIFIER_PREFIX.fullmatch(query):
        return (PREFIX_MATCH,)

    complete_identifier = COMPLETE_IDENTIFIER.fullmatch(query) is not None
    configured: list[SearchStrategy] = []
    for strategy in strategies:
        if complete_identifier and type(strategy) is IdentifierMatch and not strategy.prefix:
            strategy = replace(strategy, stop_on_unique=True)
        if type(strategy) is FuzzyMatch:
            strategy = replace(strategy, fallback_only=True)
        configured.append(strategy)
    if not any(type(strategy) is FullTextPrefixMatch for strategy in configured):
        configured.append(WORD_PREFIX)
    return tuple(configured)
