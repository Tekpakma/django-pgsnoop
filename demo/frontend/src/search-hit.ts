export type Hit = {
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

export function hitKey(hit: Hit) {
  return `${hit.model ?? hit.provider}:${hit.object_id}`;
}

export function isPublicPreview(hit: Hit) {
  // Only the built-in help page is public across every scope.
  return hit.model === null && hit.provider === "workspace" && hit.object_id === "search-help";
}
