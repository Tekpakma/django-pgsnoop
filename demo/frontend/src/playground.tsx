import { useNavigate } from "@tanstack/react-router";
import { Command } from "cmdk";
import {
  ArrowDown, ArrowUp, ArrowUpRight, BookOpen, Building2, ChevronDown, CornerDownLeft,
  FileText, ScanText, Search, ShieldCheck, Star, X,
} from "lucide-react";
import { useEffect, useEffectEvent, useRef, useState } from "react";
import type { ReactNode } from "react";
import { AssistantCommand, AssistantDetails, useAssistant } from "./assistant";
import { navigationFor } from "./navigation";
import { hitKey, isPublicPreview } from "./search-hit";
import type { Hit } from "./search-hit";
import { createSearchRequests } from "./search-requests";
import type { SearchInputs, SearchStatus } from "./search-requests";
import { useShortcuts } from "./shortcuts";

type Section = { heading?: string; hits: Hit[] };
type ResultMode = "catalog" | "shortcut" | "retained";
type ResultsView = { sections: Section[]; mode: ResultMode; notice?: string; pending?: boolean; summary?: string };

const examples = [
  { query: "intermodal freight", label: "Broad search" },
  { query: "CP-1234", label: "Exact ID" },
  { query: "nordwnd", label: "Typo" },
  { query: "biopharmaceutical", label: "Full text" },
  { query: "quarterly", label: "Finance access" },
  { query: "manifest", label: "Open a page" },
];

const tiers: Record<number, string> = {
  10: "Exact ID",
  20: "ID prefix",
  30: "Exact title",
  40: "Title prefix",
  50: "Full text",
  55: "Word prefix",
  60: "Fuzzy",
  70: "Semantic",
};

const sources = {
  "catalog.customer": { label: "Customer", icon: Building2 },
  "catalog.contract": { label: "Contract", icon: FileText },
  "catalog.article": { label: "Article", icon: BookOpen },
  Pages: { label: "Page", icon: BookOpen },
};

const shortcut = /Mac|iPhone|iPad/.test(navigator.userAgent) ? "⌘ K" : "Ctrl K";

const generatedRows = Number(
  document.querySelector<HTMLMetaElement>('meta[name="pgsnoop-demo-rows"]')?.content,
);
const datasetLabel = generatedRows > 0
  ? ` on ${generatedRows.toLocaleString()} generated records.`
  : " on sample data.";

function hitSource(hit: Hit) {
  return sources[(hit.model ?? hit.group) as keyof typeof sources]
    ?? { label: hit.group, icon: Search };
}

function TierLabel({ tier }: { tier: number }) {
  return <span className="tier" data-tier={tier}>{tiers[tier] ?? `Tier ${tier}`}</span>;
}

function ResultItem({ hit, persona, favourite, recent, mode, onSelect }: {
  hit: Hit;
  persona: string;
  favourite: boolean;
  recent: boolean;
  mode: ResultMode;
  onSelect: (hit: Hit) => void;
}) {
  const { label, icon: Icon } = hitSource(hit);
  const selectable = mode !== "retained";
  return (
    <Command.Item className="result" value={hitKey(hit)} disabled={!selectable}
      onSelect={selectable ? () => onSelect(hit) : undefined}>
      <span className="result-icon"><Icon size={18} aria-hidden="true" /></span>
      <span className="result-copy"><strong>{hit.title}</strong><span>{label}</span></span>
      <span className="result-trailing">
        {favourite && <Star size={15} className="result-star" fill="currentColor" aria-hidden="true" />}
        {recent && <span className="recent-label">Recent</span>}
        {navigationFor(hit.provider, hit.object_id, persona)
          ? <ArrowUpRight size={16} className="result-arrow" aria-hidden="true" />
          : mode === "catalog" && hit.tier > 0 ? <TierLabel tier={hit.tier} /> : null}
      </span>
    </Command.Item>
  );
}

function ResultDetails({ hit, shortcutSelected }: { hit?: Hit; shortcutSelected: boolean }) {
  const titleId = "result-details-title";
  return (
    <aside className="panel details" aria-labelledby={titleId}>
      <h2 id={titleId}><ScanText size={17} aria-hidden="true" /> Result details</h2>
      {hit ? (
        <div className="detail-content">
          <div className="detail-title">
            <span className="detail-source">{hitSource(hit).label}</span>
            <h3>{hit.title}</h3>
            {hit.description && <p>{hit.description}</p>}
          </div>
          <dl className="detail-fields">
            {hit.tier > 0 && (
              <>
                <div><dt>Match</dt><dd><TierLabel tier={hit.tier} /></dd></div>
                <div><dt>Score</dt><dd>{hit.score.toFixed(3)}</dd></div>
              </>
            )}
            <div><dt>Source</dt><dd>{hit.model ?? hit.provider}</dd></div>
            <div><dt>Object ID</dt><dd>{hit.object_id}</dd></div>
          </dl>
          {Object.keys(hit.metadata).length > 0 && (
            <details className="metadata">
              <summary>Metadata</summary>
              <pre>{JSON.stringify(hit.metadata, null, 2)}</pre>
            </details>
          )}
        </div>
      ) : <p className="detail-empty">{shortcutSelected ? "Open the shortcut to see its details." : "Search and select a result to inspect its match."}</p>}
    </aside>
  );
}

function SearchControls({ controls, onChange }: {
  controls: SearchInputs;
  onChange: (changes: Partial<SearchInputs>) => void;
}) {
  const { persona, source, fuzzy } = controls;
  return (
    <div className="controls">
      <label className="select-control">
        <ShieldCheck size={17} aria-hidden="true" />
        <span>Search as</span>
        <select value={persona} onChange={(event) => onChange({ persona: event.target.value })}>
          <option value="operations">Operations</option>
          <option value="finance">Finance</option>
          <option value="guest">Guest</option>
        </select>
        <ChevronDown size={14} className="select-chevron" aria-hidden="true" />
      </label>
      <label className="select-control">
        <span>Source</span>
        <select value={source} onChange={(event) => onChange({ source: event.target.value })}>
          <option value="all">All sources</option>
          <option value="customers">Customers</option>
          <option value="contracts">Contracts</option>
          <option value="articles">Articles</option>
          <option value="commands">Pages &amp; actions</option>
        </select>
        <ChevronDown size={14} className="select-chevron" aria-hidden="true" />
      </label>
      <button type="button" className="fuzzy-toggle" aria-pressed={fuzzy}
        onClick={() => onChange({ fuzzy: !fuzzy })}>
        <span aria-hidden="true" className="switch"><span /></span>
        Fuzzy matching
      </button>
    </div>
  );
}

function previewMatches(query: string, previous: Hit[], shortcuts: ReturnType<typeof useShortcuts>): Hit[] {
  const words = query.toLowerCase().split(/\s+/);
  const matches = new Map<string, Hit>();
  for (const hit of [...previous, ...shortcuts.favourites, ...shortcuts.recent].filter(isPublicPreview)) {
    const title = hit.title.toLowerCase();
    const key = hitKey(hit);
    if (!matches.has(key) && words.every((word) => title.includes(word))) matches.set(key, hit);
  }
  return [...matches.values()].slice(0, 20);
}

function shortcutSections(shortcuts: ReturnType<typeof useShortcuts>): Section[] {
  return [
    { heading: "Favourites", hits: shortcuts.favourites },
    { heading: "Recently opened", hits: shortcuts.recent.filter((hit) => !shortcuts.isFavourite(hit)).slice(0, 10) },
  ];
}

function resultsView(query: string, search: SearchStatus | null, previous: Hit[], shortcuts: ReturnType<typeof useShortcuts>): ResultsView {
  if (!query) {
    const notice = shortcuts.unavailable ? "Shortcuts are unavailable. Try searching." :
      "Open or star a result to find it here.";
    return { sections: shortcutSections(shortcuts), mode: "shortcut", notice, pending: shortcuts.pending };
  }
  if (search?.kind === "error") return { sections: [], mode: "catalog", notice: search.message };
  if (search?.kind === "ready") {
    const { results: hits, elapsed_ms, status } = search.payload;
    const timedOut = status === "budget_exhausted";
    const count = `${hits.length} ${hits.length === 1 ? "result shown" : "results shown"}`;
    return {
      sections: [{ hits }], mode: "catalog",
      notice: timedOut ? "Search timed out. Try again." : "No results for this search.",
      summary: timedOut ? (hits.length ? "Partial results · search timed out" : undefined) : `${count} · ${elapsed_ms.toFixed(1)} ms`,
    };
  }
  const matches = previewMatches(query, previous, shortcuts);
  if (matches.length) return { sections: [{ hits: matches }], mode: "shortcut", pending: true };
  const sections = previous.length ? [{ hits: previous }] : [];
  return { sections, mode: "retained", pending: true };
}

function ResultSections({ sections, mode, persona, shortcuts, onSelect }: {
  sections: Section[];
  mode: ResultMode;
  persona: string;
  shortcuts: ReturnType<typeof useShortcuts>;
  onSelect: (hit: Hit) => void;
}) {
  return sections.filter(({ hits }) => hits.length > 0).map(({ heading, hits }) => (
    <Command.Group key={heading ?? "catalog"} heading={heading}>
      {hits.map((hit) => (
        <ResultItem key={hitKey(hit)} hit={hit} persona={persona} favourite={shortcuts.isFavourite(hit)}
          recent={shortcuts.isRecent(hit)} mode={mode} onSelect={onSelect} />
      ))}
    </Command.Group>
  ));
}

function SearchResults({ query, persona, view, shortcuts, selected, onSelect, openingNotice, children }: {
  query: string;
  persona: string;
  view: ResultsView;
  shortcuts: ReturnType<typeof useShortcuts>;
  selected?: Hit;
  onSelect: (hit: Hit) => void;
  openingNotice: string;
  children: ReactNode;
}) {
  const { sections, mode, notice, pending, summary } = view;
  const starred = selected ? shortcuts.isFavourite(selected) : false;

  return (
    <>
      <div className="results-bar">
        <span>{query ? "Results" : "Shortcuts"}</span>
        <div className="result-actions">
          <span role="status" aria-live="polite">{summary}</span>
          {selected && (
            <button type="button" className="favourite-toggle" aria-pressed={starred}
              aria-label={`Favourite ${selected.title}`}
              onKeyDown={(event) => { if (event.key === "Enter") event.stopPropagation(); }}
              onClick={() => shortcuts.toggleFavourite(selected)}>
              <Star size={15} fill={starred ? "currentColor" : "none"} aria-hidden="true" />
              Favourite
            </button>
          )}
        </div>
      </div>

      <Command.List className="results-list" label={query ? "Search results" : "Shortcuts"} aria-busy={pending}>
        <ResultSections sections={sections} mode={mode} persona={persona} shortcuts={shortcuts} onSelect={onSelect} />
        {!pending && !sections.some(({ hits }) => hits.length) && <div className="list-message">{notice}</div>}
        {query && !pending ? children : null}
      </Command.List>
      {shortcuts.message && <p className="favourite-message" role="status">{shortcuts.message}</p>}
      {openingNotice && <p className="favourite-message" role="status">{openingNotice}</p>}
    </>
  );
}

export function Playground() {
  const [controls, setControls] = useState<SearchInputs & { revision: number }>({
    query: "", persona: "operations", source: "all", fuzzy: true, revision: 0,
  });
  const [selectedKey, setSelectedKey] = useState("");
  const [status, setStatus] = useState<SearchStatus | null>(null);
  const [previous, setPrevious] = useState<Hit[]>([]);
  const [requests] = useState(() => createSearchRequests((next) => {
    if (next?.kind === "ready") {
      setSelectedKey("");
      setPrevious(next.payload.results.filter(isPublicPreview));
    } else if (next?.kind === "error") {
      setPrevious([]);
    }
    setStatus(next);
  }));
  const [openedShortcut, setOpenedShortcut] = useState<Hit>();
  const [openingNotice, setOpeningNotice] = useState("");
  const assistant = useAssistant();
  const inputRef = useRef<HTMLInputElement>(null);
  const pasted = useRef(false);
  const opening = useRef<AbortController | null>(null);
  const navigate = useNavigate();
  const { query, persona, source, fuzzy, revision } = controls;
  const searchText = query.trim();
  const shortcuts = useShortcuts({ persona, source, revision }, !searchText);

  useEffect(() => () => {
    requests.dispose();
    opening.current?.abort();
    opening.current = null;
  }, [requests]);

  useEffect(() => {
    function focusSearch(event: KeyboardEvent) {
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "k") {
        event.preventDefault();
        inputRef.current?.focus();
        inputRef.current?.select();
      }
    }
    window.addEventListener("keydown", focusSearch);
    return () => window.removeEventListener("keydown", focusSearch);
  }, []);

  const refreshOnReturn = useEffectEvent(() => {
    if (document.visibilityState === "visible") updateSearch({}, true, true);
  });
  useEffect(() => {
    const refresh = () => refreshOnReturn();
    document.addEventListener("visibilitychange", refresh);
    return () => document.removeEventListener("visibilitychange", refresh);
  }, []);

  function updateSearch(changes: Partial<SearchInputs>, immediate = true, refresh = false) {
    const next = { ...controls, ...changes };
    if (!refresh && next.query === query && next.persona === persona && next.source === source && next.fuzzy === fuzzy) {
      return;
    }
    const scopeChanged = next.persona !== persona || next.source !== source;
    const refreshShortcuts = refresh || scopeChanged || (!!searchText && !next.query.trim());
    opening.current?.abort();
    opening.current = null;
    if (refreshShortcuts) shortcuts.discard();
    if (refreshShortcuts || next.fuzzy !== fuzzy) setPrevious([]);
    setControls({ ...next, revision: refreshShortcuts ? revision + 1 : revision });
    setSelectedKey("");
    setOpenedShortcut(undefined);
    setOpeningNotice("");
    assistant.dismiss();
    requests.run(next, immediate);
  }

  function changeQuery(value: string) {
    const immediate = pasted.current;
    pasted.current = false;
    if (value.trim() === searchText) {
      setControls({ ...controls, query: value });
      return;
    }
    updateSearch({ query: value }, immediate);
  }

  function showHit(hit: Hit) {
    setOpeningNotice("");
    shortcuts.remember(hit);
    assistant.dismiss();
    const destination = navigationFor(hit.provider, hit.object_id, persona);
    if (destination) {
      void navigate(destination);
    } else {
      setSelectedKey(hitKey(hit));
    }
  }

  function openShortcut(hit: Hit) {
    opening.current?.abort();
    const controller = new AbortController();
    opening.current = controller;
    requests.run({ ...controls, query: "" }, true);
    setOpenedShortcut(undefined);
    setOpeningNotice("Opening shortcut…");
    const timeout = window.setTimeout(() => controller.abort("timeout"), 1500);

    function unavailable() {
      setPrevious((hits) => hits.filter((candidate) => hitKey(candidate) !== hitKey(hit)));
      setOpeningNotice("This shortcut is unavailable.");
      if (searchText) requests.run(controls, true);
    }

    void shortcuts.verify(hit, controller.signal).then((verified) => {
      if (controller.signal.aborted) return;
      if (!verified) {
        unavailable();
        return;
      }
      if (searchText) updateSearch({ query: "" });
      setOpenedShortcut(verified);
      showHit(verified);
    }, () => {
      if (opening.current === controller && (!controller.signal.aborted || controller.signal.reason === "timeout")) {
        unavailable();
      }
    }).finally(() => {
      window.clearTimeout(timeout);
      if (opening.current === controller) opening.current = null;
    });
  }

  const view = resultsView(searchText, status, previous, shortcuts);
  const hits = view.sections.flatMap((section) => section.hits);
  const selected = view.mode === "retained" ? undefined :
    selectedKey ? hits.find((hit) => hitKey(hit) === selectedKey) : hits[0];
  const detailHit = view.mode === "catalog" ? selected : openedShortcut;

  return (
    <main>
      <div className="page-intro">
        <h1>Search playground</h1>
        <p>Explore ranking, fuzzy matching, and access rules{datasetLabel}</p>
      </div>

      <SearchControls controls={controls} onChange={updateSearch} />

      <div className="workspace">
        <section aria-label="Command palette">
          <Command className="panel palette" label="Catalog search" shouldFilter={false} loop
            value={selectedKey} onValueChange={setSelectedKey}>
            <div className="input-row">
              <Search size={21} aria-hidden="true" />
              <Command.Input ref={inputRef} value={query} autoComplete="off" maxLength={256}
                onInputCapture={(event) => {
                  pasted.current = (event.nativeEvent as InputEvent).inputType === "insertFromPaste";
                }}
                onValueChange={changeQuery}
                placeholder="Search customers, contracts, articles…" />
              {query && <button type="button" className="clear-search" aria-label="Clear search"
                onKeyDown={(event) => { if (event.key === "Enter") event.stopPropagation(); }}
                onClick={() => { updateSearch({ query: "" }); inputRef.current?.focus(); }}>
                <X size={16} aria-hidden="true" />
              </button>}
              <kbd>{shortcut}</kbd>
            </div>

            <SearchResults query={searchText} persona={persona} view={view}
              shortcuts={shortcuts} selected={selected} onSelect={view.mode === "shortcut" ? openShortcut : showHit}
              openingNotice={openingNotice}>
              <AssistantCommand
                query={searchText}
                status={assistant.status}
                onSelect={() => void assistant.ask({ q: searchText, persona, source, fuzzy: fuzzy ? "1" : "0" })}
              />
            </SearchResults>
            <div className="keyboard-hints" aria-label="Keyboard shortcuts">
              <span><kbd><ArrowUp size={12} aria-hidden="true" /></kbd><kbd><ArrowDown size={12} aria-hidden="true" /></kbd> Navigate</span>
              <span><kbd><CornerDownLeft size={13} aria-hidden="true" /></kbd> Open or inspect</span>
            </div>
          </Command>

          <div className="examples">
            <h2>Try a query</h2>
            <div className="example-buttons">
              {examples.map((example) => (
                <button type="button" key={example.query}
                  onClick={() => { updateSearch({ query: example.query }); inputRef.current?.focus(); }}>
                  <span>{example.label}</span>
                  <code>{example.query}</code>
                </button>
              ))}
            </div>
          </div>
        </section>
        {assistant.status ? <AssistantDetails status={assistant.status} /> : (
          <ResultDetails hit={detailHit} shortcutSelected={view.mode === "shortcut" && !!selected} />
        )}
      </div>
    </main>
  );
}
