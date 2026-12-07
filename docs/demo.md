# Demo

## Try the command palette

Run the local React demo from this checkout. It requires Node.js 20.19+ or 22.12+, `uv`, and PostgreSQL 14+ server tools on your PATH.

```sh
./demo/run.sh
```

Open `http://127.0.0.1:8765/` and press Cmd+K or Ctrl+K to focus search. Try `intermodal freight` for a broad search, `CP-1234` for identifier ranking, `nordwnd` with fuzzy matching on and off, and `quarterly` as Operations and Finance. The palette uses the server’s result order and lets you inspect each hit’s match tier and score. [cmdk filtering options](https://github.com/dip/cmdk#command-cmdk-root)

The palette sends one search after 125 ms of typing inactivity. Pasting a query, selecting an example, or changing the search scope bypasses that delay. Each palette allows one search request in flight and keeps only the newest queued edit. Django checks access for each search and stops when the higher-ranked matches fill the list.

While a query is pending, the palette can match the public Search help entry in memory. Titles from private records and restricted pages appear after the current server response. Changing persona or source clears the in-memory results immediately.

Try `os` or `vanc` to find records containing Oslo or Vancouver. The palette uses `FullTextPrefixMatch` after ordinary full-text matches, so a partially typed city can match inside a title or description.

The launcher builds the frontend, migrates and seeds a temporary PostgreSQL database, and starts Django on loopback. By default it generates 150,000 records across customers, contracts, and articles in addition to the curated examples. The generated data includes separate ownership, shared access, and common search terms that repeat across records. Press Ctrl+C to stop the server and discard its sample data. Set `PGSNOOP_DEMO_PORT` to choose another web port. The user selector is for synthetic demo data. Set `PGSNOOP_DEMO_ROWS` to change the generated corpus size.

```sh
PGSNOOP_DEMO_ROWS=300000 ./demo/run.sh
```

## Favourites

Highlight a record or page and choose **Favourite**. Clear the query to see saved items. The demo stores up to 50 references per persona in the current browser. Django resolves saved records through `search.lookup()` and checks page access each time the list loads, so the palette shows current titles and omits inaccessible items. Favourites appear in the empty-query view and regular matches keep their server ranking.

## Recently opened

Open or inspect a result to add it to **Recently opened**. The browser saves up to 128 references per persona and shows up to ten recents before you type. One authorized lookup loads favourites and recents each time the empty search view opens or is refreshed. During typing, the palette waits for the server before displaying private titles. When PostgreSQL responds, the palette shows its ordered results and labels recent items.

Opening a shortcut cancels any queued catalog search. Django rechecks access by reference before the palette shows record details or navigates to a page. An item that is no longer available is removed from the current suggestions.

## Navigation and Ask AI

Search for `search help` or switch to Operations and search for `manifest`. Selecting either page in the cmdk list opens its TanStack Router destination. Django supplies the route suggestions through the existing search provider and checks access again when the manifest loads. [TanStack code-based routing](https://tanstack.com/router/latest/docs/routing/code-based-routing)

Select **Ask AI** at the bottom of the same list to see an answer and its search context. The default demo builds a local answer from the matching records. To use Cloudflare Workers AI, set `PGSNOOP_DEMO_CF_ACCOUNT_ID`, `PGSNOOP_DEMO_CF_API_TOKEN`, and `PGSNOOP_DEMO_CF_MODEL` in the server environment before running `./demo/run.sh`. The separate AI request sends the question and up to five authorized sample excerpts after selection. [Cloudflare Workers AI API](https://developers.cloudflare.com/workers-ai/configuration/open-ai-compatibility/)

[Testing](testing.md#test-the-command-palette) shows how to run the demo's Django and browser tests.
