import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { defineConfig } from "@playwright/test";

// Only explicitly provisioned, disposable loopback fixtures. The default
// frontend CI configuration remains unchanged.
const serviceUrl = process.env.JOBSIFT_SERVICE_URL ?? "";
if (process.env.JOBSIFT_TEST_REAL_SERVICE !== "1" || process.env.NEXT_PUBLIC_JOBSIFT_LIVE !== "1" ||
    process.env.NEXT_PUBLIC_JOBSIFT_OPERATOR === "1" || !/^http:\/\/127\.0\.0\.1:\d+$/.test(serviceUrl) ||
    !process.env.JOBSIFT_SERVICE_CONFIG || !process.env.JOBSIFT_SERVICE_TEST_DB || !process.env.JOBSIFT_SERVICE_TEST_LOG) {
  throw new Error("Explicit disposable loopback service fixture is required.");
}
const prohibited = ["NEON_DATABASE_URL", "TURSO_DATABASE_URL", "TURSO_AUTH_TOKEN", "DATABASE_URL",
  "JOBSIFT_GITHUB_TOKEN", "GITHUB_TOKEN", "GH_TOKEN", "HEADCOUNTLABS_API_KEY", "GOOGLE_SERVICE_ACCOUNT_JSON",
  "JOBSIFT_OPERATOR_PROFILES"];
if (prohibited.some(name => process.env[name])) throw new Error("Disposable service fixture refuses live credentials.");
const configFile = resolve(process.env.JOBSIFT_SERVICE_CONFIG);
const fixtureDir = dirname(configFile);
const catalogue = JSON.parse(readFileSync(configFile, "utf8"));
if (catalogue.operator_id !== "fixture-operator" || catalogue.database_path !== "domain.sqlite" ||
    catalogue.origin !== serviceUrl || JSON.stringify(catalogue.allowed_client_ids) !== '["fixture-browser-client"]' ||
    resolve(process.env.JOBSIFT_SERVICE_TEST_DB) !== resolve(fixtureDir, "domain.sqlite") ||
    resolve(process.env.JOBSIFT_SERVICE_TEST_LOG) !== resolve(fixtureDir, "service.log")) {
  throw new Error("Expected synthetic browser-test catalogue and sibling evidence files.");
}
const existingChromium = process.env.JOBSIFT_TEST_CHROMIUM_EXECUTABLE;
export default defineConfig({
  testDir: "./tests", testMatch: "operator-service-live.spec.ts", workers: 1,
  reporter: "list", timeout: 120000,
  use: { baseURL: "http://127.0.0.1:3218", viewport: { width: 360, height: 850 }, headless: true,
    ...(existingChromium ? { launchOptions: { executablePath: existingChromium,
      args: ["--no-sandbox", "--disable-setuid-sandbox", "--disable-dev-shm-usage", "--disable-gpu", "--single-process"] } }
      : { channel: "chrome" }) },
  webServer: [
    { command: 'cd .. && python3 -m job_scout.service > "$JOBSIFT_SERVICE_TEST_LOG" 2>&1',
      url: `${serviceUrl}/healthz`, reuseExistingServer: false, timeout: 120000 },
    { command: "npm run dev -- --webpack --port 3218", url: "http://127.0.0.1:3218/owner-login",
      reuseExistingServer: false, timeout: 120000 },
  ],
});
