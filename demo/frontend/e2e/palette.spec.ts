import { expect, test } from "@playwright/test";
import { execFileSync } from "node:child_process";
import { fileURLToPath } from "node:url";

const searchApi = /\/api\/search\/\?/;
const repo = fileURLToPath(new URL("../../..", import.meta.url));

function gate() {
  let resolve!: () => void;
  const promise = new Promise<void>((done) => { resolve = done; });
  return { promise, resolve };
}

function setFinanceGrant(granted: boolean) {
  const action = granted ? "Permission.objects.get_or_create(**key)" : "Permission.objects.filter(**key).delete()";
  const code = [
    "from tests.catalog.models import Customer, Permission",
    'key = dict(customer=Customer.objects.get(business_id="CP-1234"), principal=2)',
    action,
  ].join("\n");
  execFileSync(process.env.PGSNOOP_TEST_PYTHON ?? ".venv/bin/python", [
    "-m", "django", "shell", "--settings=demo.settings", "-c", code,
  ], { cwd: repo });
}

test("an ID prefix narrows to one actionable record when the ID is complete", async ({ page }) => {
  await page.goto("/");
  const input = page.locator("[cmdk-input]");
  const records = page.locator('[cmdk-item][data-value^="catalog."]');

  await input.fill("CP-12");
  await expect(records).toHaveCount(2);
  await expect(records.filter({ hasText: "Nordwind Supply" })).toBeVisible();

  await input.fill("CP-1234");
  await expect(records).toHaveCount(1);
  await expect(records.first()).toContainText("Nordwind Engineering");
  await expect(records.first()).toHaveAttribute("aria-selected", "true");
  await input.press("Enter");
  await input.fill("");
  await expect(records.first()).toContainText("Nordwind Engineering");
});

test("permission revocation removes a saved private title before and after the next lookup", async ({ page }) => {
  await page.goto("/");
  const input = page.locator("[cmdk-input]");
  const saved = page.getByRole("option", { name: /Nordwind Engineering/ });
  await page.getByLabel("Search as").selectOption("finance");
  await input.fill("CP-1234");
  await expect(saved).toBeVisible();
  await page.getByRole("button", { name: "Favourite Nordwind Engineering" }).click();
  await input.fill("");
  await expect(saved).toBeVisible();

  const started = gate();
  const release = gate();
  setFinanceGrant(false);
  try {
    await page.route(searchApi, async (route) => {
      started.resolve();
      await release.promise;
      await route.continue();
    });
    const refreshedSearch = page.waitForResponse(searchApi);
    await input.fill("Nordwind Engineering");
    await started.promise;
    await expect(saved).toBeHidden();
    release.resolve();
    const catalog = await (await refreshedSearch).json();
    expect(catalog.results.map((hit: { title: string }) => hit.title)).not.toContain("Nordwind Engineering");

    const refreshedShortcuts = page.waitForResponse("**/api/search/favourites/");
    await input.fill("");
    const shortcuts = await (await refreshedShortcuts).json();
    expect(shortcuts.results).toEqual([]);
    await expect(saved).toBeHidden();
  } finally {
    release.resolve();
    setFinanceGrant(true);
  }
});

test("a delayed response from the previous persona stays out of the palette", async ({ page }) => {
  const financeFetched = gate();
  const operationsStarted = gate();
  const releaseFinance = gate();
  const releaseOperations = gate();
  await page.route(searchApi, async (route) => {
    const persona = new URL(route.request().url()).searchParams.get("persona");
    if (persona === "finance") {
      const response = await route.fetch();
      const catalog = await response.json();
      expect(catalog.results.map((hit: { title: string }) => hit.title)).toContain("Quarterly Freight");
      financeFetched.resolve();
      await releaseFinance.promise;
      await route.fulfill({ response });
    } else {
      operationsStarted.resolve();
      await releaseOperations.promise;
      await route.continue();
    }
  });
  try {
    await page.goto("/");
    const persona = page.getByLabel("Search as");
    const financeResult = page.getByRole("option").filter({
      has: page.locator("strong", { hasText: /^Quarterly Freight$/ }),
    });
    await persona.selectOption("finance");
    await page.locator("[cmdk-input]").fill("Quarterly Freight");
    await financeFetched.promise;
    await persona.selectOption("operations");
    releaseFinance.resolve();
    await operationsStarted.promise;
    await expect(financeResult).toBeHidden();

    const currentResponse = page.waitForResponse(searchApi);
    releaseOperations.resolve();
    await currentResponse;
    await expect(page.getByText(/\d+ results? shown/)).toBeVisible();
    await expect(financeResult).toBeHidden();
  } finally {
    releaseFinance.resolve();
    releaseOperations.resolve();
  }
});

test("an empty search timeout has different feedback from a completed miss", async ({ page }) => {
  await page.route(searchApi, (route) => {
    const query = new URL(route.request().url()).searchParams.get("q");
    const status = query === "timed out" ? "budget_exhausted" : "complete";
    return route.fulfill({ json: { results: [], elapsed_ms: 10, status } });
  });
  await page.goto("/");
  const input = page.locator("[cmdk-input]");
  await input.fill("timed out");
  await expect(page.getByText("Search timed out. Try again.")).toBeVisible();
  await input.fill("completed miss");
  await expect(page.getByText("No results for this search.")).toBeVisible();
});
