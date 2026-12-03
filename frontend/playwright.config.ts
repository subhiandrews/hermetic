import { defineConfig } from "@playwright/test";

// The smoke test drives a running dashboard (the compose stack in docker/docker-compose.dashboard.yml):
//   E2E_BASE_URL=http://localhost:8080 E2E_API_TOKEN=<the stack's HERMETIC_API_TOKEN> npm run e2e
export default defineConfig({
  testDir: "e2e",
  timeout: 30_000,
  expect: { timeout: 10_000 },
  retries: process.env.CI ? 1 : 0,
  reporter: process.env.CI ? [["list"], ["html", { open: "never" }]] : "list",
  use: {
    baseURL: process.env.E2E_BASE_URL ?? "http://localhost:8080",
    // Off in CI: a trace records the ingest token the smoke test sends, and CI uploads the report.
    trace: process.env.CI ? "off" : "retain-on-failure",
    screenshot: "only-on-failure",
  },
  projects: [{ name: "chromium", use: { browserName: "chromium" } }],
});
