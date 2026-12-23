import { defineConfig, devices } from "@playwright/test";

// The smoke test runs the built UI against the real API and a seeded control database
// on a local CockroachDB. It needs JOBCONSOLE_TEST_URL; see e2e/seed_and_serve.py.
const port = Number(process.env.JOBCONSOLE_E2E_PORT ?? 8765);
const python = process.env.JOBCONSOLE_PYTHON ?? "python3";

if (!process.env.JOBCONSOLE_TEST_URL) {
  throw new Error("JOBCONSOLE_TEST_URL is not set: the smoke test needs a local CockroachDB");
}

export default defineConfig({
  testDir: "e2e",
  timeout: 60_000,
  retries: 0,
  workers: 1,
  reporter: [["list"]],
  use: { baseURL: `http://127.0.0.1:${port}`, trace: "off" },
  projects: [{ name: "chromium", use: { ...devices["Desktop Chrome"] } }],
  webServer: {
    command: `${python} e2e/seed_and_serve.py`,
    url: `http://127.0.0.1:${port}/api/healthz`,
    reuseExistingServer: false,
    timeout: 60_000,
    stdout: "pipe",
    stderr: "pipe",
    // SIGTERM lets the seed script drop its database on the way out.
    gracefulShutdown: { signal: "SIGTERM", timeout: 10_000 },
  },
});
