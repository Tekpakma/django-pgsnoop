import { useEffect, useRef, useState } from "react";
import { hitKey } from "./search-hit";
import type { Hit } from "./search-hit";

type Reference = { source: string; object_id: string };
type Saved = Record<string, Reference[]>;
type Scope = { persona: string; source: string; revision: number };
type ShortcutKind = "favourites" | "recent";

const storageKeys = {
  favourites: "pgsnoop.demo.favourites.v1",
  recent: "pgsnoop.demo.recent.v1",
};
const maxFavourites = 50;
const maxRecent = 128;

function referenceKey(reference: Reference) {
  return `${reference.source}:${reference.object_id}`;
}

function referenceFor(hit: Hit): Reference | undefined {
  const source = hit.model ?? hit.provider;
  if (source) return { source, object_id: hit.object_id };
}

function isReference(value: unknown): value is Reference {
  if (!value || typeof value !== "object") return false;
  const { source, object_id } = value as Partial<Reference>;
  return typeof source === "string" && source.length > 0 && source.length <= 255
    && typeof object_id === "string" && object_id.length > 0 && object_id.length <= 255
    && !source.includes("\0") && !object_id.includes("\0");
}

function readSaved(kind: ShortcutKind, limit: number): Saved {
  try {
    const stored: unknown = JSON.parse(localStorage.getItem(storageKeys[kind]) ?? "{}");
    if (!stored || typeof stored !== "object" || Array.isArray(stored)) return {};
    return Object.fromEntries(
      Object.entries(stored)
        .filter((entry): entry is [string, unknown[]] => Array.isArray(entry[1]))
        .map(([persona, refs]) => [persona, refs.filter(isReference).slice(0, limit)
          .map(({ source, object_id }) => ({ source, object_id }))]),
    );
  } catch {
    return {};
  }
}

async function lookupShortcuts(scope: Pick<Scope, "persona" | "source">, references: Reference[], signal: AbortSignal, preview = false) {
  const csrf = document.querySelector<HTMLMetaElement>('meta[name="pgsnoop-csrf-token"]')?.content ?? "";
  const response = await fetch("/api/search/favourites/", {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-CSRFToken": csrf },
    body: JSON.stringify({ persona: scope.persona, source: scope.source, references, preview }),
    signal,
  });
  if (!response.ok) throw new Error("Shortcut lookup failed.");
  const payload: { results: Hit[] } = await response.json();
  return payload.results;
}

export function useShortcuts({ persona, source, revision }: Scope, showSaved: boolean) {
  const [saved, setSaved] = useState(() => ({
    favourites: readSaved("favourites", maxFavourites), recent: readSaved("recent", maxRecent),
  }));
  const latestSaved = useRef(saved);
  const warming = useRef<AbortController | null>(null);
  const [batch, setBatch] = useState<{ revision: number; hits: Hit[] | null }>();
  const [confirmed, setConfirmed] = useState<{ revision: number; hits: Map<string, Hit | null> }>();
  const [message, setMessage] = useState<{ persona: string; text: string } | null>(null);
  const favouriteRefs = saved.favourites[persona] ?? [];
  const recentRefs = saved.recent[persona] ?? [];

  useEffect(() => {
    if (!showSaved) return;
    const { favourites, recent } = latestSaved.current;
    const refs = [...(favourites[persona] ?? []), ...(recent[persona] ?? [])];
    if (refs.length === 0) return;
    const references = [...new Map(refs.map((ref) => [referenceKey(ref), ref])).values()];
    const controller = new AbortController();
    warming.current = controller;
    const timer = window.setTimeout(() => {
      if (!controller.signal.aborted) setBatch({ revision, hits: null });
      controller.abort();
    }, 1500);
    async function load() {
      try {
        const hits = await lookupShortcuts({ persona, source }, references, controller.signal, true);
        if (!controller.signal.aborted) setBatch({ revision, hits });
      } catch {
        if (!controller.signal.aborted) setBatch({ revision, hits: null });
      } finally {
        window.clearTimeout(timer);
      }
    }
    void load();
    return () => {
      window.clearTimeout(timer);
      controller.abort();
    };
  }, [persona, source, revision, showSaved]);

  function discard() {
    warming.current?.abort();
    warming.current = null;
    setBatch(undefined);
    setConfirmed(undefined);
  }

  function save(kind: ShortcutKind, refs: Reference[]) {
    const current = latestSaved.current;
    const next = { ...current, [kind]: { ...current[kind], [persona]: refs } };
    latestSaved.current = next;
    setSaved(next);
    try {
      localStorage.setItem(storageKeys[kind], JSON.stringify(next[kind]));
      if (kind === "favourites") setMessage(null);
    } catch {
      if (kind === "favourites") setMessage({ persona, text: "Favourites will last for this session." });
    }
  }

  function updateConfirmed(key: string, hit: Hit | null) {
    const { favourites, recent } = latestSaved.current;
    const savedKeys = new Set([...(favourites[persona] ?? []), ...(recent[persona] ?? [])].map(referenceKey));
    setConfirmed((current) => {
      const hits = new Map(current?.revision === revision ? current.hits : undefined);
      hits.set(key, hit);
      // Only saved references need to stay warm when the user has opened many results.
      return { revision, hits: new Map([...hits].filter(([key]) => savedKeys.has(key))) };
    });
  }

  function toggleFavourite(hit: Hit) {
    const reference = referenceFor(hit);
    if (!reference) return;
    const key = hitKey(hit);
    const refs = latestSaved.current.favourites[persona] ?? [];
    const others = refs.filter((ref) => referenceKey(ref) !== key);
    if (others.length !== refs.length) {
      save("favourites", others);
      return;
    }
    if (refs.length >= maxFavourites) {
      setMessage({ persona, text: `Remove a favourite to save another. The limit is ${maxFavourites}.` });
      return;
    }
    save("favourites", [reference, ...refs]);
    updateConfirmed(key, hit);
  }

  function remember(hit: Hit) {
    const reference = referenceFor(hit);
    if (!reference) return;
    const key = hitKey(hit);
    const refs = latestSaved.current.recent[persona] ?? [];
    if (!refs[0] || referenceKey(refs[0]) !== key) {
      save("recent", [reference, ...refs.filter((ref) => referenceKey(ref) !== key)].slice(0, maxRecent));
    }
    updateConfirmed(key, hit);
  }

  async function verify(hit: Hit, signal: AbortSignal) {
    const reference = referenceFor(hit);
    if (!reference) return;
    const [verified] = await lookupShortcuts({ persona, source }, [reference], signal);
    if (!signal.aborted) updateConfirmed(hitKey(hit), verified ?? null);
    return verified;
  }

  const currentBatch = batch?.revision === revision ? batch : undefined;
  const currentConfirmed = confirmed?.revision === revision ? confirmed.hits : undefined;
  const known = new Map(currentBatch?.hits?.map((hit) => [hitKey(hit), hit]));
  for (const [key, hit] of currentConfirmed ?? []) {
    if (hit) known.set(key, hit);
    else known.delete(key);
  }
  const visible = (refs: Reference[]) => refs.map((ref) => known.get(referenceKey(ref))).filter((hit) => hit !== undefined);
  const favouriteKeys = new Set(favouriteRefs.map(referenceKey));
  const recentKeys = new Set(recentRefs.map(referenceKey));
  return {
    favourites: visible(favouriteRefs), recent: visible(recentRefs),
    pending: !currentBatch && [...favouriteKeys, ...recentKeys].some((key) => !currentConfirmed?.has(key)),
    unavailable: currentBatch?.hits === null,
    message: message?.persona === persona ? message.text : null,
    isFavourite: (hit: Hit) => favouriteKeys.has(hitKey(hit)),
    isRecent: (hit: Hit) => recentKeys.has(hitKey(hit)),
    toggleFavourite, remember, verify, discard,
  };
}
