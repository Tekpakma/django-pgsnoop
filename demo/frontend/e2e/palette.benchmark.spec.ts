import { expect, test } from "@playwright/test";
import { writeFile } from "node:fs/promises";

type Timing = { response_visible_ms: number; has_model_result: boolean };

declare global {
  interface Window { paletteTiming: Promise<Timing> }
}

const reportPath = process.env.PGSNOOP_BROWSER_BENCHMARK_REPORT;
const cases = [
  { query: "CP-1234", persona: "operations", outcome: "hit" },
  { query: "os", persona: "operations", outcome: "hit" },
  { query: "nordwnd", persona: "operations", outcome: "hit" },
  { query: "intermodal freight", persona: "operations", outcome: "hit" },
  { query: "CP-1234", persona: "finance", outcome: "hit" },
  { query: "zqxv system xyzq", persona: "guest", outcome: "miss" },
] as const;

function p95(values: number[]) {
  return values.length ? [...values].sort((a, b) => a - b)[Math.ceil(values.length * 0.95) - 1] : null;
}

test("measure first fresh catalog results in cmdk", async ({ page }) => {
  test.skip(!reportPath, "Set PGSNOOP_BROWSER_BENCHMARK_REPORT to run the load benchmark.");
  test.setTimeout(90_000);

  const requests: string[] = [];
  page.on("request", (request) => {
    const url = new URL(request.url());
    if (url.pathname === "/api/search/") requests.push(url.searchParams.get("q") ?? "");
  });
  await page.goto("/");
  const input = page.locator("[cmdk-input]");
  const generatedRows = Number(await page.locator('meta[name="pgsnoop-demo-rows"]').getAttribute("content"));
  const samples = [];
  for (let iteration = 0; iteration < 10; iteration++) {
    for (const item of cases) {
      await input.fill("");
      await page.getByText("Shortcuts", { exact: true }).first().waitFor();
      await page.getByLabel("Search as").selectOption(item.persona);

      await input.evaluate((element: HTMLInputElement, query) => {
        const palette = element.closest("[cmdk-root]")!;
        const status = palette.querySelector(".results-bar [aria-live]")!;
        const list = palette.querySelector("[cmdk-list]")!;
        window.paletteTiming = new Promise<Timing>((resolve) => {
          let started: number | undefined;
          const recordLastInput = () => {
            if (element.value === query) started = performance.now();
          };
          const observer = new MutationObserver(() => {
            if (started === undefined || list.getAttribute("aria-busy") === "true") return;
            if (!status.textContent && !list.querySelector(".list-message")) return;
            observer.disconnect();
            element.removeEventListener("input", recordLastInput, true);
            const since = started;
            requestAnimationFrame(() => resolve({
              response_visible_ms: performance.now() - since,
              has_model_result: !!list.querySelector('[cmdk-item][data-value^="catalog."]'),
            }));
          });
          element.addEventListener("input", recordLastInput, true);
          observer.observe(palette, { childList: true, subtree: true, characterData: true, attributes: true });
        });
      }, item.query);

      const requestOffset = requests.length;
      const responsePromise = page.waitForResponse((response) => {
        const url = new URL(response.url());
        return url.pathname === "/api/search/" && url.searchParams.get("q") === item.query;
      });
      await input.pressSequentially(item.query, { delay: 14 });
      const response = await responsePromise;
      expect(response.ok()).toBe(true);
      const payload = await response.json();
      const timing = await page.evaluate(() => window.paletteTiming);
      samples.push({
        ...item,
        ...timing,
        search_requests: requests.slice(requestOffset),
        status: payload.status as string,
        api_ms: payload.elapsed_ms as number,
      });
    }
  }

  const hits = samples.filter((sample) => sample.outcome === "hit" && sample.has_model_result);
  const report = {
    generated_rows: generatedRows,
    samples: samples.length,
    fresh_results: hits.length,
    first_fresh_result_p95_ms: p95(hits.map((sample) => sample.response_visible_ms)),
    api_p95_ms: p95(samples.map((sample) => sample.api_ms)),
    incomplete: samples.filter((sample) => sample.status === "budget_exhausted").length,
    search_requests: samples.reduce((total, sample) => total + sample.search_requests.length, 0),
    measurements: samples,
  };
  await writeFile(reportPath!, JSON.stringify(report, null, 2) + "\n");
  for (const sample of samples) {
    expect(sample.search_requests).toEqual([sample.query]);
    if (sample.status === "complete") {
      expect(sample.has_model_result, sample.query).toBe(sample.outcome === "hit");
    }
  }
});
