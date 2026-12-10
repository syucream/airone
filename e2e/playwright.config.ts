import path from "node:path";

import { defineConfig, devices } from "@playwright/test";

// E2E_RECORD=1 keeps a video and a trace of every test, not only failed ones,
// so a passing run can be attached to a pull request as evidence.
const record = process.env.E2E_RECORD === "1";

const port = Number(process.env.E2E_PORT ?? 4173);
const testResultsDir = path.resolve(process.cwd(), "e2e", "test-results");

export default defineConfig({
  testDir: ".",
  testMatch: /.*\.spec\.ts/,
  testIgnore:
    process.env.PAGODA_BUNDLE_DELIVERY === "1"
      ? []
      : "**/bundle-delivery.spec.ts",
  timeout: 30_000,
  expect: {
    timeout: 10_000,
  },
  fullyParallel: false,
  workers: 1,
  reporter: [
    ["list"],
    ["json", { outputFile: path.join(testResultsDir, "results.json") }],
    [
      "html",
      { open: "never", outputFolder: path.join(testResultsDir, "html") },
    ],
  ],
  outputDir: path.join(testResultsDir, "artifacts"),
  use: {
    baseURL: `http://127.0.0.1:${port}`,
    trace: record ? "on" : "retain-on-failure",
    screenshot: "only-on-failure",
    video: record
      ? { mode: "on", size: { width: 1280, height: 720 } }
      : "retain-on-failure",
  },
  webServer: {
    command: `E2E_PORT=${port} node server.mjs`,
    url: `http://127.0.0.1:${port}/ui/`,
    reuseExistingServer: !process.env.CI,
    timeout: 120_000,
  },
  projects: [
    {
      name: "chromium",
      use: { ...devices["Desktop Chrome"] },
    },
  ],
});
