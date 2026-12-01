import { Command } from "cmdk";
import { Sparkles } from "lucide-react";
import { useEffect, useRef, useState } from "react";

type AssistantAnswer = {
  answer: string;
  sources: string[];
  mode: "demo" | "workers-ai";
};

type AssistantStatus =
  | { kind: "pending" }
  | { kind: "ready"; payload: AssistantAnswer }
  | { kind: "error"; message: string };

export function AssistantDetails({ status }: { status: AssistantStatus }) {
  return (
    <aside className="panel details" aria-labelledby="assistant-details-title">
      <h2 id="assistant-details-title"><Sparkles size={17} aria-hidden="true" /> Ask AI</h2>
      <div className="detail-content assistant-content" aria-live="polite">
        {status.kind === "pending" ? <p>Preparing an answer…</p> : null}
        {status.kind === "error" ? <p>{status.message}</p> : null}
        {status.kind === "ready" ? (
          <>
            <span className="detail-source">
              {status.payload.mode === "demo" ? "Local demo answer" : "Cloudflare Workers AI"}
            </span>
            <p className="assistant-answer">{status.payload.answer}</p>
            {status.payload.sources.length > 0 ? (
              <div className="assistant-sources">
                <h3>Search context</h3>
                <ul>
                  {status.payload.sources.map((source, index) => <li key={`${index}:${source}`}>{source}</li>)}
                </ul>
              </div>
            ) : null}
          </>
        ) : null}
      </div>
    </aside>
  );
}

async function requestAssistant(inputs: Record<string, string>, signal: AbortSignal): Promise<AssistantAnswer> {
  const csrf = document.querySelector<HTMLMetaElement>('meta[name="pgsnoop-csrf-token"]')?.content ?? "";
  const response = await fetch("/api/search/ask/", {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-CSRFToken": csrf },
    body: JSON.stringify(inputs),
    signal,
  });
  if (!response.ok) throw new Error("The assistant could not answer this request.");
  return response.json();
}

export function useAssistant() {
  const [status, setStatus] = useState<AssistantStatus | null>(null);
  const request = useRef<AbortController | null>(null);

  useEffect(() => () => request.current?.abort(), []);

  function dismiss() {
    request.current?.abort();
    setStatus(null);
  }

  async function ask(inputs: Record<string, string>) {
    if (status?.kind === "pending" || status?.kind === "ready") return;
    const controller = new AbortController();
    request.current = controller;
    setStatus({ kind: "pending" });

    try {
      const payload = await requestAssistant(inputs, controller.signal);
      if (!controller.signal.aborted) setStatus({ kind: "ready", payload });
    } catch (error) {
      if (!controller.signal.aborted) {
        const message = error instanceof Error ? error.message : "The assistant is unavailable.";
        setStatus({ kind: "error", message });
      }
    }
  }

  return { status, dismiss, ask };
}

export function AssistantCommand({
  query, status, onSelect,
}: {
  query: string;
  status: AssistantStatus | null;
  onSelect: () => void;
}) {
  return (
    <Command.Item className="result assistant-result" value="assistant:ask" onSelect={onSelect}>
      <span className="result-icon"><Sparkles size={18} aria-hidden="true" /></span>
      <span className="result-copy">
        <strong>{status?.kind === "ready" ? "AI answer" : "Ask AI"}</strong>
        <span>{status?.kind === "pending" ? "Preparing an answer…" : query}</span>
      </span>
    </Command.Item>
  );
}
