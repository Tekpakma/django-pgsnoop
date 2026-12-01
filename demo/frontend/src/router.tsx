import { createRootRoute, createRoute, createRouter, Link, Outlet } from "@tanstack/react-router";
import { ArrowLeft, Database } from "lucide-react";
import { HELP_PATH, MANIFEST_PATH } from "./navigation";
import { Playground } from "./playground";

function AppShell() {
  return (
    <>
      <header className="app-header">
        <div className="header-inner">
          <div className="wordmark"><span><Database size={16} aria-hidden="true" /></span> pgsnoop</div>
          <div className="environment"><span aria-hidden="true" /> Local PostgreSQL</div>
        </div>
      </header>
      <Outlet />
    </>
  );
}

function BackToSearch() {
  return <Link to="/" className="back-link"><ArrowLeft size={16} aria-hidden="true" /> Back to search</Link>;
}

function HelpPage() {
  return (
    <main className="route-page">
      <BackToSearch />
      <h1>Search help</h1>
      <div className="panel route-content">
        <p>Search by identifier, title, or a keyword from the description.</p>
        <p>Use the arrow keys to select a result and press Enter to inspect a record, open a page, or ask AI.</p>
      </div>
    </main>
  );
}

type Manifest = { reference: string; route: string; status: string };
type ManifestResult = { kind: "ready"; manifest: Manifest } | { kind: "denied" };

function ManifestPage() {
  const result = manifestRoute.useLoaderData();
  return (
    <main className="route-page">
      <BackToSearch />
      <h1>Shipment manifest</h1>
      <div className="panel route-content">
        {result.kind === "denied" ? <p>The shipment manifest is available to Operations.</p> : (
          <dl className="detail-fields">
            <div><dt>Reference</dt><dd>{result.manifest.reference}</dd></div>
            <div><dt>Route</dt><dd>{result.manifest.route}</dd></div>
            <div><dt>Status</dt><dd>{result.manifest.status}</dd></div>
          </dl>
        )}
      </div>
    </main>
  );
}

function RouteError() {
  return (
    <main className="route-page">
      <BackToSearch />
      <h1>Page unavailable</h1>
      <p>Return to the search playground and try again.</p>
    </main>
  );
}

const rootRoute = createRootRoute({ component: AppShell, notFoundComponent: RouteError });
const playgroundRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/",
  component: Playground,
});
const helpRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: HELP_PATH,
  component: HelpPage,
});
const manifestRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: MANIFEST_PATH,
  validateSearch: (search: Record<string, unknown>) => ({
    persona: typeof search.persona === "string" ? search.persona : "guest",
  }),
  loaderDeps: ({ search: { persona } }) => ({ persona }),
  async loader({ deps, abortController }): Promise<ManifestResult> {
    const params = new URLSearchParams({ persona: deps.persona });
    const response = await fetch(`/api/shipments/manifest/?${params}`, { signal: abortController.signal });
    if (response.status === 403) return { kind: "denied" };
    if (!response.ok) throw new Error("The shipment manifest is unavailable.");
    return { kind: "ready", manifest: await response.json() };
  },
  component: ManifestPage,
  errorComponent: RouteError,
});

export const router = createRouter({
  routeTree: rootRoute.addChildren([playgroundRoute, helpRoute, manifestRoute]),
});

declare module "@tanstack/react-router" {
  interface Register {
    router: typeof router;
  }
}
