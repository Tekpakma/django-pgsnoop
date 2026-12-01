from collections.abc import Iterable

from pgsnoop import ProviderHit, SearchContext, Tier, search

from .access import can_view_manifest

PAGES = (
    ProviderHit(
        "manifest",
        "Open shipment manifest",
        "View the shipment manifest for the current transport window.",
        url="/shipments/manifest",
        group="Pages",
    ),
    ProviderHit(
        "search-help",
        "Search help",
        "Use an identifier, a few words from a title, or a term from the description.",
        url="/help",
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
            if (hit.key != "manifest" or can_view_manifest(context))
            and query.casefold() in hit.title.casefold()
        )
        return tuple(sorted(authorized, key=lambda hit: hit.key))[:limit]


search.register_provider(PlaygroundCommands())
