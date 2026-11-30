import { Command } from "cmdk";
import {
  ArrowDown, ArrowUp, BookOpen, Building2, ChevronDown, CornerDownLeft,
  Database, FileText, ScanText, Search, ShieldCheck, Zap,
} from "lucide-react";
import { useEffect, useRef, useState } from "react";

type Hit = {
  object_id: string;
  title: string;
  description: string;
  group: string;
  tier: number;
  score: number;
  metadata: Record<string, unknown>;
  model: string | null;
  provider: string | null;
};

type SearchPayload = { results: Hit[]; elapsed_ms: number };
type SearchStatus =
  | { kind: "ready"; payload: SearchPayload }
  | { kind: "error"; message: string };

type Controls = {
  query: string;
  persona: string;
  source: string;
  fuzzy: boolean;
};

const examples = [
  { query: "intermodal freight", label: "Broad search" },
  { query: "CP-1234", label: "Exact ID" },
  { query: "nordwnd", label: "Typo" },
  { query: "biopharmaceutical", label: "Full text" },
  { query: "quarterly", label: "Finance access" },
  { query: "manifest", label: "Action" },
];

const tiers: Record<number, string> = {
  10: "Exact ID",
  20: "ID prefix",
  30: "Exact title",
  40: "Title prefix",
  50: "Full text",
  60: "Fuzzy",
  70: "Semantic",
};

const sources = {
  "catalog.customer": { label: "Customer", icon: Building2 },
  "catalog.contract": { label: "Contract", icon: FileText },
  "catalog.article": { label: "Article", icon: BookOpen },
  Actions: { label: "Action", icon: Zap },
  Pages: { label: "Page", icon: BookOpen },
};

const shortcut = /Mac|iPhone|iPad/.test(navigator.userAgent) ? "⌘ K" : "Ctrl K";

const generatedRows = Number(
  document.querySelector<HTMLMetaElement>('meta[name="pgsnoop-demo-rows"]')?.content,
);
const datasetLabel = generatedRows > 0
  ? ` on ${generatedRows.toLocaleString()} generated records.`
  : " on sample data.";

function hitKey(hit: Hit) {
  return `${hit.model ?? hit.provider}:${hit.object_id}`;
}

function hitSource(hit: Hit) {
  return sources[(hit.model ?? hit.group) as keyof typeof sources]
    ?? { label: hit.group, icon: Search };
}

function TierLabel({ tier }: { tier: number }) {
  return <span className="tier" data-tier={tier}>{tiers[tier] ?? `Tier ${tier}`}</span>;
}

function ResultDetails({ hit }: { hit?: Hit }) {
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
            <div><dt>Match</dt><dd><TierLabel tier={hit.tier} /></dd></div>
            <div><dt>Score</dt><dd>{hit.score.toFixed(3)}</dd></div>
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
      ) : <p className="detail-empty">Search and select a result to inspect its match.</p>}
    </aside>
  );
}

export function Playground() {
  const [controls, setControls] = useState<Controls & { revision: number }>({
    query: "nordwind", persona: "operations", source: "all", fuzzy: true, revision: 0,
  });
  const [response, setResponse] = useState<{ revision: number; status: SearchStatus } | null>(null);
  const [selectedKey, setSelectedKey] = useState<string | null>(null);
  const inputRef = useRef<HTMLInputElement>(null);
  const { query, persona, source, fuzzy, revision } = controls;
  const status = response?.revision === revision ? response.status : null;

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

  useEffect(() => {
    if (!query.trim()) return;

    const controller = new AbortController();
    const params = new URLSearchParams({ q: query.trim(), persona, source, fuzzy: fuzzy ? "1" : "0" });

    async function requestSearch() {
      try {
        const response = await fetch(`/api/search/?${params}`, { signal: controller.signal });
        if (!response.ok) throw new Error("Search is unavailable. Check the local Django server.");
        const payload: SearchPayload = await response.json();
        if (!controller.signal.aborted) setResponse({ revision, status: { kind: "ready", payload } });
      } catch (error) {
        if (!controller.signal.aborted) {
          const message = error instanceof Error ? error.message : "Search is unavailable.";
          setResponse({ revision, status: { kind: "error", message } });
        }
      }
    }

    const timer = window.setTimeout(requestSearch, 140);
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [query, persona, source, fuzzy, revision]);

  function updateSearch(changes: Partial<Controls>) {
    const next = { ...controls, ...changes };
    if (next.query === query && next.persona === persona && next.source === source && next.fuzzy === fuzzy) {
      return;
    }
    setControls({ ...next, revision: revision + 1 });
    setSelectedKey(null);
  }

  const payload = status?.kind === "ready" ? status.payload : null;
  const hits = payload?.results ?? [];
  const selected = hits.find((hit) => hitKey(hit) === selectedKey) ?? hits[0];
  const pending = Boolean(query.trim()) && status === null;
  const notice = status?.kind === "error" ? status.message
    : query.trim() ? "No results for this search."
    : "Enter an identifier, title, or keyword.";

  return (
    <>
      <header className="app-header">
        <div className="header-inner">
          <div className="wordmark"><span><Database size={16} aria-hidden="true" /></span> pgsnoop</div>
          <div className="environment"><span aria-hidden="true" /> Local PostgreSQL</div>
        </div>
      </header>
      <main>
        <div className="page-intro">
          <h1>Search playground</h1>
          <p>Explore ranking, fuzzy matching, and access rules{datasetLabel}</p>
        </div>

        <div className="controls">
          <label className="select-control">
            <ShieldCheck size={17} aria-hidden="true" />
            <span>Search as</span>
            <select value={persona} onChange={(event) => updateSearch({ persona: event.target.value })}>
              <option value="operations">Operations</option>
              <option value="finance">Finance</option>
              <option value="guest">Guest</option>
            </select>
            <ChevronDown size={14} className="select-chevron" aria-hidden="true" />
          </label>
          <label className="select-control">
            <span>Source</span>
            <select value={source} onChange={(event) => updateSearch({ source: event.target.value })}>
              <option value="all">All sources</option>
              <option value="customers">Customers</option>
              <option value="contracts">Contracts</option>
              <option value="articles">Articles</option>
              <option value="commands">Pages &amp; actions</option>
            </select>
            <ChevronDown size={14} className="select-chevron" aria-hidden="true" />
          </label>
          <button type="button" className="fuzzy-toggle" aria-pressed={fuzzy}
            onClick={() => updateSearch({ fuzzy: !fuzzy })}>
            <span aria-hidden="true" className="switch"><span /></span>
            Fuzzy matching
          </button>
        </div>

        <div className="workspace">
          <section aria-label="Command palette">
            <Command className="panel palette" label="Catalog search" shouldFilter={false} loop>
              <div className="input-row">
                <Search size={21} aria-hidden="true" />
                <Command.Input ref={inputRef} value={query} autoComplete="off" maxLength={256}
                  onValueChange={(value) => updateSearch({ query: value })}
                  placeholder="Search customers, contracts, articles…" />
                <kbd>{shortcut}</kbd>
              </div>

              <div className="results-bar">
                <span>Results</span>
                <span role="status" aria-live="polite">
                  {payload ? `${hits.length} ${hits.length === 1 ? "result shown" : "results shown"} · ${payload.elapsed_ms.toFixed(1)} ms` : null}
                </span>
              </div>

              <Command.List className="results-list" label="Search results">
                {pending ? <Command.Loading className="list-message">Searching…</Command.Loading> : null}
                {!pending && hits.length === 0 ? <div className="list-message">{notice}</div> : null}
                {hits.map((hit) => {
                  const key = hitKey(hit);
                  const { label, icon: Icon } = hitSource(hit);
                  return (
                    <Command.Item className="result" key={key} value={key} onSelect={() => setSelectedKey(key)}>
                      <span className="result-icon"><Icon size={18} aria-hidden="true" /></span>
                      <span className="result-copy"><strong>{hit.title}</strong><span>{label}</span></span>
                      <TierLabel tier={hit.tier} />
                    </Command.Item>
                  );
                })}
              </Command.List>
              <div className="keyboard-hints" aria-label="Keyboard shortcuts">
                <span><kbd><ArrowUp size={12} aria-hidden="true" /></kbd><kbd><ArrowDown size={12} aria-hidden="true" /></kbd> Navigate</span>
                <span><kbd><CornerDownLeft size={13} aria-hidden="true" /></kbd> Inspect</span>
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
          <ResultDetails hit={selected} />
        </div>
      </main>
    </>
  );
}
