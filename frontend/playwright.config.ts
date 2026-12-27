import { defineConfig } from "@playwright/test";
export default defineConfig({
  testDir: "./tests",
  // Node fixtures run separately; Google preparation uses a real HTTPS dev server.
  testIgnore: ["**/tests/api/google-sheet-owner-access.test.mjs", "**/tests/api/google-sheet-owner-server.test.mjs", "**/tests/api/targeted-paused-registration-receipt.test.mjs", "**/tests/api/targeted-paused-registration-server.test.mjs", "**/tests/google-sheet-prepare-only.spec.ts"],
  fullyParallel: false,
  workers: 1,
  reporter: "list",
  use: {
    baseURL: "http://127.0.0.1:3000",
    viewport: { width: 1440, height: 900 },
    headless: true,
    channel: "chrome",
    screenshot: "only-on-failure",
  },
  webServer: {
    command: "npm run dev",
    url: "http://127.0.0.1:3000/jobs",
    reuseExistingServer: !process.env.CI,
    timeout: 120000,
  },
});
