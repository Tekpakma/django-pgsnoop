from collections.abc import Iterable

from pgsnoop import ProviderHit, SearchContext, Tier, search

PAGES = (
    ProviderHit(
        "manifest",
        "Open shipment manifest",
        "View the shipment manifest for the current transport window.",
        group="Actions",
    ),
    ProviderHit(
        "search-help",
        "Search help",
        "Use an identifier, a few words from a title, or a term from the description.",
        group="Pages",
    ),
)


class PlaygroundCommands:
    key = "workspace"
    tier = Tier.TITLE_PREFIX
    deferred = False

    def search(self, query: str, context: SearchContext, *, limit: int) -> Iterable[ProviderHit]:
        authorized = (
            hit
            for hit in PAGES
            if (hit.group != "Actions" or context.attributes.get("principal") == 1)
            and query.casefold() in hit.title.casefold()
        )
        return tuple(sorted(authorized, key=lambda hit: hit.key))[:limit]


search.register_provider(PlaygroundCommands())
