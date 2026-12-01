import { linkOptions } from "@tanstack/react-router";

export const HELP_PATH = "/help";
export const MANIFEST_PATH = "/shipments/manifest";

export function navigationFor(provider: string | null, id: string, persona: string) {
  if (provider !== "workspace") return;
  if (id === "search-help") return linkOptions({ to: HELP_PATH });
  if (id === "manifest") return linkOptions({ to: MANIFEST_PATH, search: { persona } });
}
