import { defineConfig } from "@playwright/test";
import { fileURLToPath } from "node:url";

const baseURL = "http://127.0.0.1:8767";

export default defineConfig({
  testDir: "./e2e",
  workers: 1,
  use: { baseURL, channel: process.env.PLAYWRIGHT_CHROMIUM_CHANNEL, trace: "retain-on-failure" },
  webServer: {
    cwd: fileURLToPath(new URL("../..", import.meta.url)),
    command: '"$PGSNOOP_TEST_PYTHON" -m django runserver 127.0.0.1:8767 --settings=demo.settings --noreload --insecure',
    env: { PGSNOOP_TEST_PYTHON: process.env.PGSNOOP_TEST_PYTHON ?? ".venv/bin/python" },
    url: baseURL,
  },
});
