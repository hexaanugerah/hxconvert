import { defineConfig, devices } from "@playwright/test";

// Browser tests run against the real Next.js UI with the HTTP API mocked per
// test (see e2e/mock-api.ts), so they need no backend, database, or worker.
export default defineConfig({
  testDir: "./e2e",
  fullyParallel: false,
  workers: 1,
  timeout: 60_000,
  expect: { timeout: 10_000 },
  reporter: [["list"]],
  use: {
    baseURL: "http://127.0.0.1:3000",
    // Use the Chrome already installed on the machine instead of downloading
    // Playwright's own browser build.
    channel: "chrome",
    headless: true,
    trace: "retain-on-failure",
  },
  projects: [{ name: "chrome", use: { ...devices["Desktop Chrome"] } }],
  webServer: {
    command: "npm run dev",
    url: "http://127.0.0.1:3000",
    reuseExistingServer: !process.env.CI,
    timeout: 180_000,
    env: { NEXT_PUBLIC_API_URL: "http://127.0.0.1:8000" },
  },
});
