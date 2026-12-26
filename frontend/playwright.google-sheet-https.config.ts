import { defineConfig } from "@playwright/test";

// This suite uses only synthetic browser responses and the local fixture UI.
// Refuse live configuration instead of inheriting credentials by accident.
const prohibited = ["NEON_DATABASE_URL", "TURSO_DATABASE_URL", "TURSO_AUTH_TOKEN", "DATABASE_URL",
  "JOBSIFT_GITHUB_TOKEN", "GITHUB_TOKEN", "GH_TOKEN", "GOOGLE_SERVICE_ACCOUNT_JSON",
  "JOBSIFT_GOOGLE_OAUTH_CLIENT_SECRET", "JOBSIFT_GOOGLE_OAUTH_CLIENT_ID", "JOBSIFT_GOOGLE_PICKER_API_KEY",
  "JOBSIFT_OPERATOR_PROFILES", "HEADCOUNTLABS_API_KEY"];
if (prohibited.some(name => process.env[name]) || process.env.JOBSIFT_GOOGLE_OWNER_SETUP_ENABLED === "true") {
  throw new Error("Google Sheet browser fixture refuses live credentials or setup mode.");
}
export default defineConfig({
  testDir: "./tests", testMatch: "google-sheet-prepare-only.spec.ts", workers: 1,
  fullyParallel: false, reporter: "list",
  use: { baseURL: "https://127.0.0.1:3443", viewport: { width: 1440, height: 900 },
    headless: true, channel: "chrome", screenshot: "only-on-failure", ignoreHTTPSErrors: true, serviceWorkers: "block" },
  webServer: {
    command: "bash tests/google-sheet-https-server.sh",
    url: "https://127.0.0.1:3443/clients/new", ignoreHTTPSErrors: true, reuseExistingServer: false, timeout: 120000,
    gracefulShutdown: { signal: "SIGTERM", timeout: 5000 },
    env: { NEXT_TELEMETRY_DISABLED: "1", NEXT_PUBLIC_JOBSIFT_OPERATOR: "0", NEXT_PUBLIC_JOBSIFT_LIVE: "0",
      JOBSIFT_REQUIRE_OWNER_AUTH: "0", JOBSIFT_GOOGLE_OWNER_SETUP_ENABLED: "false" },
  },
});
