import type { Hit } from "./search-hit";

export type SearchInputs = { query: string; persona: string; source: string; fuzzy: boolean };
type SearchPayload = {
  results: Hit[];
  elapsed_ms: number;
  status: "complete" | "prefix" | "budget_exhausted";
};
export type SearchStatus =
  | { kind: "ready"; payload: SearchPayload }
  | { kind: "error"; message: string };

const typingPauseMs = 125;
const requestTimeoutMs = 1500;

export function createSearchRequests(onStatus: (status: SearchStatus | null) => void) {
  let latest: { inputs: SearchInputs; readyAt: number } | undefined;
  let active: AbortController | undefined;
  let timer: ReturnType<typeof setTimeout> | undefined;

  async function send() {
    clearTimeout(timer);
    if (active || !latest) return;
    const job = latest;
    const remaining = job.readyAt - performance.now();
    if (remaining > 0) {
      timer = setTimeout(() => void send(), remaining);
      return;
    }

    const controller = new AbortController();
    active = controller;
    const deadline = setTimeout(() => controller.abort(), requestTimeoutMs);
    const { query, persona, source, fuzzy } = job.inputs;
    const params = new URLSearchParams({ q: query, persona, source, fuzzy: fuzzy ? "1" : "0" });

    try {
      const response = await fetch(`/api/search/?${params}`, { signal: controller.signal });
      if (!response.ok) throw new Error("Search is unavailable. Try again.");
      const payload: SearchPayload = await response.json();
      if (latest === job) onStatus({ kind: "ready", payload });
    } catch (error) {
      if (latest === job) {
        const message = controller.signal.aborted ? "Search timed out. Try again." :
          error instanceof Error ? error.message : "Search is unavailable. Try again.";
        onStatus({ kind: "error", message });
      }
    } finally {
      clearTimeout(deadline);
      active = undefined;
      if (latest === job) latest = undefined;
      void send();
    }
  }

  return {
    run(inputs: SearchInputs, immediate: boolean) {
      const query = inputs.query.trim();
      latest = query ? {
        inputs: { ...inputs, query },
        readyAt: performance.now() + (immediate ? 0 : typingPauseMs),
      } : undefined;
      onStatus(null);
      // Let the active request finish before sending the latest edit.
      void send();
    },
    dispose() {
      clearTimeout(timer);
      latest = undefined;
      active?.abort();
    },
  };
}
