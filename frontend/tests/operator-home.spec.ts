import { expect, test } from "@playwright/test";
import { readOperatorJson } from "../lib/operator-response";

test("production operator opens Home and separates daily work from settings", async ({ page }) => {
  test.skip(
    process.env.NEXT_PUBLIC_JOBSIFT_OPERATOR !== "1",
    "Run with NEXT_PUBLIC_JOBSIFT_OPERATOR=1 to verify production operator routing.",
  );

  const ownerTestKey = process.env.JOBSIFT_OWNER_TEST_KEY;
  expect(ownerTestKey, "Set a temporary owner key for operator browser tests").toMatch(/^[A-Za-z0-9_-]{43}$/);
  await page.goto("/");
  await expect(page).toHaveURL(/\/owner-login/);
  await page.getByLabel("Owner access key").fill(ownerTestKey!);
  await page.getByRole("button", { name: "Unlock JobSift" }).click();
  await expect(page).toHaveURL(/\/dashboard\/?$/);
  await expect(page.locator(".operator-driving-home")).toBeVisible();
  await expect(page.locator(".brand-symbol svg")).toHaveCount(1);
  await expect(page.getByRole("heading", { name: "Home", level: 1 })).toBeVisible();
  await expect(page.locator(".operator-hero-emblem svg")).toHaveCount(1);
  await expect(page.locator(".operator-driving-metrics svg")).toHaveCount(2);

  await expect(page.locator("#manual-controls")).toHaveCount(0);
  await expect(page.locator(".operations-primary-action")).toBeHidden();
  const nav = page.getByRole("navigation", { name: "Primary navigation" });
  await expect(nav.getByRole("link", { name: "Home" })).toHaveAttribute(
    "aria-current",
    "page",
  );
  await expect(nav.locator("a")).toHaveText([
    "Home",
    "Search",
    "Review",
    "Sheets",
  ]);
  await expect(page.getByRole("link", { name: "Settings" }).first()).toHaveAttribute(
    "href",
    "/settings",
  );
  await expect(page.getByRole("link", { name: "JobSift" })).toHaveAttribute(
    "href",
    "/dashboard",
  );

  await nav.getByRole("link", {name:"Search"}).click();
  await expect(page).toHaveURL(/\/operations\/?$/);
  await expect(page.getByRole("heading", {name:"Find Jobs"})).toBeVisible();
  await expect(page.getByRole("button", {name:"Run inventory refresh"})).toBeDisabled();
  const protectedSearch = page.getByRole("region", { name: "Protected US search" });
  const protectedLink = protectedSearch.getByRole("link", { name: "View source workflow" });
  await expect(protectedLink).toHaveAttribute("href", "https://github.com/NicoCipher/JobSift/actions/workflows/refresh-live-inventory.yml");
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(protectedLink).toBeVisible();
  expect((await protectedLink.boundingBox())?.height ?? 0).toBeGreaterThanOrEqual(44);
  await page.setViewportSize({ width: 1440, height: 900 });
  await expect(page.getByRole("heading", {name:"System Status"})).toHaveCount(0);
  await page.getByRole("link", {name:"Settings"}).first().click();
  await expect(page).toHaveURL(/\/settings\/?$/);
  await expect(page.getByRole("heading", {name:"Automation", exact:true})).toBeVisible();
  await expect(page.getByRole("heading", {name:"Connection & recovery"})).toBeVisible();
  await expect(page.getByRole("heading", {name:"Appearance & accessibility"})).toBeVisible();
  await expect(page.getByRole("button", {name:"Resume automatic sourcing"})).toBeDisabled();
  await page.goto("/clients");
  await page.getByRole("link", { name: "JobSift" }).click();
  await expect(page).toHaveURL(/\/dashboard\/?$/);

  await page.goto("/jobs");
  await expect(page).toHaveURL(/\/dashboard\/?$/);
  await page.goto("/dashboard");
  await expect(page).toHaveURL(/\/dashboard\/?$/);
});


test("signed Home and Search distinguish caps, schedule, and protected search on a phone", async ({ page }, testInfo) => {
  test.skip(process.env.NEXT_PUBLIC_JOBSIFT_OPERATOR !== "1", "Runs on the signed operator UI.");
  const ownerTestKey = process.env.JOBSIFT_OWNER_TEST_KEY;
  expect(ownerTestKey).toMatch(/^[A-Za-z0-9_-]{43}$/);
  let dispatches = 0;
  await page.route("**/api/control/status**", route => route.fulfill({
    status: 200, contentType: "application/json",
    body: JSON.stringify({ data: {
      control_ready: true,
      source_runtime: { ready: false, request: null },
      inventory: { name: "Sourcing", state: "active", url: "https://example.com", runs: [] },
      delivery: { name: "Delivery", state: "active", url: "https://example.com", runs: [] },
      operator_snapshot: { complete: true, truncated: false, observed_at: "2026-10-09T12:00:00Z",
        control_request_id: null, confirmed_control_request_id: null, state_error: null, run: null,
        profiles: [{ action: "status", profile_id: "0123456789abcdef", profile_status: "active",
          delivery_mode: "auto", daily_quota: 100, sheet_status: "ready", delivered_today: 42,
          batch_id: null, selected_count: null, recovery_required: false, operator_managed: true,
          client_name: "Example US client", destination_name: "Example US Sheet", pending_items: [] }],
      },
    } }),
  }));
  await page.route("**/api/control/dispatch**", route => { dispatches++; return route.abort(); });
  await page.setViewportSize({ width: 360, height: 800 });
  await page.goto("/");
  await page.getByLabel("Owner access key").fill(ownerTestKey!);
  await page.getByRole("button", { name: "Unlock JobSift" }).click();
  await expect(page).toHaveURL(/\/dashboard\/?$/);
  await expect(page.getByRole("heading", { name: "No batches waiting" })).toBeVisible();
  await expect(page.locator(".operator-driving-home").getByRole("progressbar",{name:"Reported cap usage"})).toHaveAttribute("aria-valuetext","42 links counted toward a cap of 100");
  const neonTransfer = page.locator(".js-budget-list .js-row").filter({ hasText: "Monthly Neon transfer" });
  await expect(neonTransfer.getByText("Unknown", { exact: true })).toBeVisible();
  await expect(neonTransfer.getByText(/not live-measured here/)).toBeVisible();
  const neonLink = neonTransfer.getByRole("link", { name: "Open Neon usage" });
  await expect(neonLink).toHaveAttribute("href", "https://console.neon.tech/app/projects");
  await expect(neonLink).toHaveAttribute("target", "_blank");
  await expect(neonLink).toHaveAttribute("rel", "noopener noreferrer");
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(361);
  if (process.env.JOBSIFT_UI_EVIDENCE === "1") await page.screenshot({ path: testInfo.outputPath("home-phone.png") });
  await page.getByRole("navigation", { name: "Primary navigation" }).getByRole("link", { name: "Search" }).click();
  await expect(page.getByText("Inventory schedule: Enabled", { exact: true })).toBeVisible();
  await expect(page.getByText(/Protected US search is unavailable/)).toBeVisible();
  const form = page.locator(".operations-primary-action");
  expect(await form.evaluate(element => Boolean(element.compareDocumentPosition(document.querySelector(".js-protected-search-action")!) & Node.DOCUMENT_POSITION_FOLLOWING))).toBe(true);
  const refreshBottom = await form.getByRole("button", { name: "Run inventory refresh" }).evaluate(element => element.getBoundingClientRect().bottom);
  const dockTop = await page.locator(".mobile-dock").evaluate(element => element.getBoundingClientRect().top);
  expect(refreshBottom).toBeLessThanOrEqual(dockTop);
  await expect(page.getByRole("button", { name: "Source now" })).toHaveCount(0);
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(361);
  if (process.env.JOBSIFT_UI_EVIDENCE === "1") await page.screenshot({ path: testInfo.outputPath("search-phone.png") });
  await page.setViewportSize({ width: 1440, height: 900 });
  await expect(page.getByRole("heading", { name: "Find Jobs" })).toBeVisible();
  await expect(page.getByText("Inventory schedule: Enabled", { exact: true })).toBeVisible();
  expect(dispatches).toBe(0);
});

test("unexpected upstream replies never imply a delivery was confirmed", async () => {
  await expect(readOperatorJson(new Response("<html>Gateway unavailable</html>", {
    status: 503, headers: { "Content-Type": "text/html" },
  }))).rejects.toThrow(/temporarily unavailable/);
  await expect(readOperatorJson(new Response("not JSON", {
    status: 202, headers: { "Content-Type": "text/plain" },
  }))).rejects.toThrow(/not be verified/);
  await expect(readOperatorJson(new Response(JSON.stringify({ error: { message: "Client state has changed" } }), {
    status: 409, headers: { "Content-Type": "application/json" },
  }))).rejects.toThrow("Client state has changed");
});

test("an unavailable operator status shows a retry without opening unsafe controls", async ({ page }) => {
  test.skip(process.env.NEXT_PUBLIC_JOBSIFT_OPERATOR === "1", "Runs in isolated fixture mode.");
  let isUnavailable = true;
  await page.route("**/api/control/status**", (route) =>
    route.fulfill({
      status: isUnavailable ? 503 : 200,
      contentType: "application/json",
      body: isUnavailable
        ? JSON.stringify({error: {message: "Temporary status outage"}})
        : JSON.stringify({data: {
            control_ready: true,
            inventory: {name: "Sourcing", state: "active", url: "https://example.com", runs: []},
            delivery: {name: "Delivery", state: "active", url: "https://example.com", runs: []},
            operator_snapshot: {complete: true, truncated: false, profiles: [],
              run: null, observed_at: null, confirmed_control_request_id: null, state_error: null},
          }}),
    }),
  );
  await page.goto("/operations");
  await expect(page.locator(".operator-notice[data-tone=error]")).toContainText("Temporary status outage");
  await expect(page.locator(".operations-primary-action")).toBeHidden();
  isUnavailable = false;
  await page.getByRole("button", { name: "Try again" }).click();
  await expect(page.getByRole("heading", { name: "No client delivery state reported yet" })).toBeVisible();
});

test("fixture development mode retains its authored Jobs test surface", async ({ page }) => {
  test.skip(
    process.env.NEXT_PUBLIC_JOBSIFT_OPERATOR === "1" || process.env.NEXT_PUBLIC_JOBSIFT_LIVE === "1",
    "This assertion only applies to the isolated fixture development mode.",
  );
  await page.goto("/");
  await expect(page).toHaveURL(/\/jobs\/?$/);
});

test("the guided home does not invent figures when client state is unverified", async ({ page }) => {
  test.skip(process.env.NEXT_PUBLIC_JOBSIFT_OPERATOR === "1", "Runs in isolated fixture mode.");
  await page.route("**/api/control/status**", (route) =>
    route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        data: {
          control_ready: true,
          inventory: { name: "Sourcing", state: "active", url: "https://example.com", runs: [] },
          delivery: { name: "Delivery", state: "active", url: "https://example.com", runs: [] },
          operator_snapshot: {
            complete: false, observed_at: null, control_request_id: null,
            confirmed_control_request_id: null, state_error: "Authoritative state is unavailable.",
            run: null, profiles: [], truncated: false,
          },
        },
      }),
    }),
  );

  await page.goto("/operations");
  const home = page.locator(".operator-driving-home");
  await expect(home.getByRole("heading", { name: "Waiting for a verified update" })).toBeVisible();
  await expect(home.locator(".operator-driving-metrics dd")).toHaveText(["—", "—", "—"]);
  await expect(page.locator(".operations-primary-action")).toBeHidden();
  await expect(home.getByRole("button", { name: "Check status" })).toBeVisible();
});

test("the guided home prioritises a real review batch and keeps tuning hidden", async ({ page }) => {
  test.skip(process.env.NEXT_PUBLIC_JOBSIFT_OPERATOR === "1", "Runs in isolated fixture mode.");
  await page.route("**/api/control/status**", (route) =>
    route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        data: {
          control_ready: true,
          inventory: { name: "Sourcing", state: "active", url: "https://example.com", runs: [] },
          delivery: { name: "Delivery", state: "active", url: "https://example.com", runs: [] },
          operator_snapshot: {
            complete: true, observed_at: "2026-10-09T12:00:00Z", control_request_id: null,
            confirmed_control_request_id: null, state_error: null, run: null, truncated: false,
            profiles: [{
              action: "status", profile_id: "0123456789abcdef", profile_status: "active",
              delivery_mode: "review", daily_quota: 100, sheet_status: "ready",
              delivered_today: 7, batch_id: "test-batch", batch_status: "pending",
              requested_quota: 100, selected_count: 2, shortfall: 98,
              fresh_eligible_employers: 2, match_eligible_postings: 2,
              needs_review_postings: 0, selection_eligible_postings: 2,
              stale_posting_suppressed_groups: 0, company_cap_suppressed_groups: 0,
              pending_items: [{ ordinal: 0, title: "Software Engineer",
                company: "Test Company", link: "https://example.com/job", platform: "test" }],
              pending_items_truncated: true, recovery_required: false,
              client_funnel: null, operator_managed: true, client_name: "Test Client",
              destination_name: "Test Sheet", sheet_handle: null, control_capability: null,
            }],
          },
        },
      }),
    }),
  );

  await page.goto("/operations");
  const home = page.locator(".operator-driving-home");
  await expect(home.getByRole("heading", { name: "Jobs are waiting for your decision" })).toBeVisible();
  await expect(home.locator(".operator-driving-metrics dd")).toHaveText(["1", "7", "2"]);
  await expect(home.getByRole("link", { name: "Review waiting jobs" })).toHaveAttribute("href", "#review-queue");
  await expect(page.getByRole("heading", { name: "2 jobs are waiting for approval" })).toBeVisible();
  await expect(page.locator("#manual-controls")).not.toHaveAttribute("open", "");
});


test("empty client state is not zero jobs delivered", async ({ page }) => {
  test.skip(process.env.NEXT_PUBLIC_JOBSIFT_OPERATOR === "1", "Runs in isolated fixture mode.");
  await page.route("**/api/control/status**", (route) =>
    route.fulfill({
      status: 200, contentType: "application/json",
      body: JSON.stringify({
        data: {
          control_ready: true,
          inventory: { name: "Sourcing", state: "active", url: "https://example.com", runs: [] },
          delivery: { name: "Delivery", state: "active", url: "https://example.com", runs: [] },
          operator_snapshot: {
            complete: true, observed_at: "2026-10-09T12:00:00Z", control_request_id: null,
            confirmed_control_request_id: null, state_error: null, run: null,
            profiles: [], truncated: false,
          },
        },
      }),
    }),
  );

  await page.goto("/operations");
  const home = page.locator(".operator-driving-home");
  await expect(home.getByRole("heading", { name: "No client delivery state reported yet" })).toBeVisible();
  await expect(home.locator(".operator-driving-metrics dd")).toHaveText(["0", "—", "0"]);
  await expect(home.getByRole("link", { name: "Open sheets" })).toHaveAttribute("href", "/clients");
});

test("failed operation gives one direct link to its recorded activity", async ({ page }) => {
  test.skip(process.env.NEXT_PUBLIC_JOBSIFT_OPERATOR === "1", "Runs in isolated fixture mode.");
  await page.route("**/api/control/status**", (route) =>
    route.fulfill({
      status: 200, contentType: "application/json",
      body: JSON.stringify({
        data: {
          control_ready: true,
          inventory: { name: "Sourcing", state: "active", url: "https://example.com", runs: [] },
          delivery: { name: "Delivery", state: "active", url: "https://example.com", runs: [] },
          operator_snapshot: {
            complete: true, observed_at: "2026-10-09T12:00:00Z", control_request_id: null,
            confirmed_control_request_id: null, state_error: null, profiles: [], truncated: false,
            run: { id: 14, run_number: 14, status: "completed", conclusion: "failure",
              kind: "inventory", created_at: "2026-10-09T11:55:00Z",
              updated_at: "2026-10-09T12:00:00Z", url: "https://example.com/failure" },
          },
        },
      }),
    }),
  );

  await page.goto("/operations");
  const home = page.locator(".operator-driving-home");
  const activity = page.locator("#last-activity");
  await expect(home.getByRole("heading", { name: "The last reported operation failed" })).toBeVisible();
  await expect(activity).not.toHaveAttribute("open", "");
  await home.getByRole("link", { name: "View last activity" }).click();
  await expect(activity).toHaveAttribute("open", "");
  await expect(activity.getByText("failure")).toBeVisible();
  await expect(activity.getByRole("link", { name: "Open full activity details" }))
    .toHaveAttribute("href", "https://example.com/failure");
  await expect(page.locator("#manual-controls")).not.toHaveAttribute("open", "");
});

test("private owner navigation stays usable at 360px", async ({ page }) => {
  test.skip(
    process.env.NEXT_PUBLIC_JOBSIFT_OPERATOR !== "1",
    "Owner mobile dock exists only in production operator mode.",
  );
  const ownerTestKey = process.env.JOBSIFT_OWNER_TEST_KEY;
  expect(ownerTestKey).toMatch(/^[A-Za-z0-9_-]{43}$/);
  await page.setViewportSize({ width: 360, height: 800 });
  await page.goto("/");
  await page.getByLabel("Owner access key").fill(ownerTestKey!);
  await page.getByRole("button", { name: "Unlock JobSift" }).click();
  await expect(page).toHaveURL(/\/dashboard\/?$/);
  await expect(page.locator(".mobile-dock")).toBeVisible();
  await expect(page.locator(".mobile-dock a")).toHaveCount(4);
  const tabs = await page.locator(".mobile-dock a").evaluateAll(elements => elements.map(element => {
    const rect = element.getBoundingClientRect();
    return { top: rect.top, width: rect.width, height: rect.height };
  }));
  expect(new Set(tabs.map(tab => tab.top)).size).toBe(1);
  expect(tabs.every(tab => tab.width >= 44 && tab.height >= 44)).toBe(true);
  await expect(page.locator(".mobile-dock a[aria-current=page]")).toContainText("Home");
  await expect(page.locator(".workspace-navigation")).toBeHidden();
  const width = await page.evaluate(() => document.documentElement.scrollWidth);
  expect(width).toBeLessThanOrEqual(360);
});

test("mobile owner overview stays readable without exposing manual controls", async ({ page }) => {
  test.skip(process.env.NEXT_PUBLIC_JOBSIFT_OPERATOR === "1", "Runs in isolated fixture mode.");
  await page.setViewportSize({ width: 360, height: 800 });
  await page.route("**/api/control/status**", (route) =>
    route.fulfill({
      status: 200, contentType: "application/json",
      body: JSON.stringify({
        data: {
          control_ready: true,
          inventory: { name: "Sourcing", state: "active", url: "https://example.com", runs: [] },
          delivery: { name: "Delivery", state: "active", url: "https://example.com", runs: [] },
          operator_snapshot: {
            complete: false, observed_at: null, control_request_id: null,
            confirmed_control_request_id: null, state_error: "State unavailable.",
            run: null, profiles: [], truncated: false,
          },
        },
      }),
    }),
  );
  await page.goto("/operations");
  await expect(page.locator(".operator-driving-home")).toBeVisible();
  await expect(page.locator(".operations-primary-action")).toBeHidden();
  const width = await page.evaluate(() => document.documentElement.scrollWidth);
  expect(width).toBeLessThanOrEqual(360);
});


test("paused delivery is explained before suggesting review of waiting jobs", async ({ page }) => {
  test.skip(process.env.NEXT_PUBLIC_JOBSIFT_OPERATOR === "1", "Runs in isolated fixture mode.");
  const profile = (id: string, client: string, status: string, batchId: string | null) => ({
    action: "status", profile_id: id, profile_status: status,
    delivery_mode: "review", daily_quota: 100, sheet_status: "ready",
    delivered_today: 2, batch_id: batchId, batch_status: batchId ? "pending" : null,
    requested_quota: 100, selected_count: batchId ? 2 : null, shortfall: batchId ? 98 : null,
    fresh_eligible_employers: 2, match_eligible_postings: 2, needs_review_postings: 0,
    selection_eligible_postings: 2, stale_posting_suppressed_groups: 0,
    company_cap_suppressed_groups: 0, pending_items: [], pending_items_truncated: false,
    recovery_required: false, client_funnel: null, operator_managed: true,
    client_name: client, destination_name: "Client Sheet", sheet_handle: null,
    control_capability: null,
  });
  await page.route("**/api/control/status**", (route) => route.fulfill({
    status: 200, contentType: "application/json",
    body: JSON.stringify({
      data: {
        control_ready: true,
        inventory: { name: "Sourcing", state: "active", url: "https://example.com", runs: [] },
        delivery: { name: "Delivery", state: "active", url: "https://example.com", runs: [] },
        operator_snapshot: {
          complete: true, observed_at: "2026-10-09T12:00:00Z",
          control_request_id: null, confirmed_control_request_id: null,
          state_error: null, run: null, truncated: false,
          profiles: [
            profile("0123456789abcdef", "Paused Client", "paused", "batch-paused"),
            profile("fedcba9876543210", "Active Client", "active", "batch-active"),
          ],
        },
      },
    }),
  }));

  await page.goto("/operations");
  const home = page.locator(".operator-driving-home");
  await expect(home.getByRole("heading", { name: "A sheet is paused" })).toBeVisible();
  await expect(home.getByRole("link", { name: "View paused sheets" })).toHaveAttribute("href", "/clients");
  await expect(home.getByRole("link", { name: "Review waiting jobs" })).toHaveCount(0);
});

test("client details and maintenance actions stay closed by default", async ({ page }) => {
  test.skip(process.env.NEXT_PUBLIC_JOBSIFT_OPERATOR === "1", "Runs in isolated fixture mode.");
  await page.route("**/api/control/status**", (route) => route.fulfill({
    status: 200, contentType: "application/json",
    body: JSON.stringify({
      data: {
        control_ready: true,
        inventory: { name: "Sourcing", state: "active", url: "https://example.com", runs: [] },
        delivery: { name: "Delivery", state: "active", url: "https://example.com", runs: [] },
        operator_snapshot: {
          complete: true, observed_at: "2026-10-09T12:00:00Z",
          confirmed_control_request_id: null, state_error: null, run: null,
          truncated: false, profiles: [{
            action: "status", profile_id: "0123456789abcdef", profile_status: "active",
            delivery_mode: "review", daily_quota: 100, sheet_status: "ready",
            delivered_today: 7, batch_id: null, batch_status: null,
            requested_quota: null, selected_count: null, shortfall: null,
            pending_items: [], pending_items_truncated: false, recovery_required: false,
            client_funnel: null, operator_managed: true, client_name: "Test Client",
            destination_name: "Test Sheet", sheet_handle: null, control_capability: null,
          }],
        },
      },
    }),
  }));

  await page.goto("/clients");
  const card = page.locator(".client-card").filter({ hasText: "Test Client" });
  await expect(card).toBeVisible();
  await expect(card.getByText("counted in report")).toBeVisible();
  await expect(card.getByText("Sheet ready", { exact: true })).toBeVisible();
  const actions = card.locator(".client-more-actions");
  await expect(actions).not.toHaveAttribute("open", "");
  await expect(actions.getByRole("button", { name: "Check Google Sheet" })).toBeHidden();
  await actions.locator("summary").click();
  await expect(actions.getByRole("button", { name: "Check Google Sheet" })).toBeVisible();
  await expect(page.getByRole("button", { name: "Find jobs now" })).toBeHidden();
});


test("connection guidance opens the real System Status panel", async ({ page }) => {
  test.skip(process.env.NEXT_PUBLIC_JOBSIFT_OPERATOR === "1", "Runs in isolated fixture mode.");
  await page.route("**/api/control/status**", (route) => route.fulfill({
    status: 200, contentType: "application/json",
    body: JSON.stringify({
      data: {
        control_ready: false,
        inventory: { name: "Sourcing", state: "inactive", url: "https://example.com", runs: [] },
        delivery: { name: "Delivery", state: "inactive", url: "https://example.com", runs: [] },
        operator_snapshot: {
          complete: false, observed_at: null, confirmed_control_request_id: null,
          state_error: "Controls are not configured.", run: null, profiles: [], truncated: false,
        },
      },
    }),
  }));
  await page.goto("/operations");
  const link = page.locator(".operator-driving-home").getByRole("link", { name: "View connection details" });
  await expect(link).toHaveAttribute("href", "#system-status");
  await link.click();
  await expect(page.locator("#manual-controls")).toHaveAttribute("open", "");
  await expect(page.getByRole("heading", { name: "System Status" })).toBeVisible();
  await expect.poll(() => page.evaluate(() => document.activeElement?.id)).toBe("system-status");
});

test("disabled client Sheet has a guarded re-enable action, not a repeated status check", async ({ page }) => {
  test.skip(process.env.NEXT_PUBLIC_JOBSIFT_OPERATOR === "1", "Runs in isolated fixture mode.");
  const operations: string[] = [];
  await page.route("**/api/control/dispatch", (route) => {
    operations.push((route.request().postDataJSON() as { operation: string }).operation);
    return route.fulfill({ status: 401, contentType: "application/json", body: JSON.stringify({
      error: { code: "OWNER_AUTH_REQUIRED", message: "Owner sign-in is required." },
    }) });
  });
  await page.route("**/api/control/status**", (route) => route.fulfill({
    status: 200, contentType: "application/json",
    body: JSON.stringify({
      data: {
        control_ready: true,
        inventory: { name: "Sourcing", state: "active", url: "https://example.com", runs: [] },
        delivery: { name: "Delivery", state: "active", url: "https://example.com", runs: [] },
        operator_snapshot: {
          complete: true, observed_at: "2026-10-09T12:00:00Z", state_error: null,
          confirmed_control_request_id: null, run: null, truncated: false,
          profiles: [{
            action: "status", profile_id: "0123456789abcdef", profile_status: "paused",
            delivery_mode: "review", daily_quota: 100, sheet_status: "disabled",
            delivered_today: 0, batch_id: null, batch_status: null,
            requested_quota: null, selected_count: null, shortfall: null,
            pending_items: [], pending_items_truncated: false, recovery_required: false,
            client_funnel: null, operator_managed: true, client_name: "Test Client",
            destination_name: "Test Sheet", sheet_handle: null, control_capability: null,
          }],
        },
      },
    }),
  }));
  await page.goto("/clients");
  const card = page.locator(".client-card").filter({ hasText: "Test Client" });
  await card.getByRole("button", { name: "Verify and re-enable Sheet" }).click();
  const confirm = page.getByRole("dialog", { name: "Reconnect Google Sheet?" });
  await expect(confirm).toBeVisible();
  expect(operations).toHaveLength(0);
  await confirm.getByRole("button", { name: "Verify and enable" }).click();
  await expect.poll(() => operations.length).toBe(1);
  expect(operations).toEqual(["sheet-enable"]);
  await expect(page.locator(".operator-notice[data-tone=error]")).toContainText("Owner sign-in is required.");
  await expect(page.locator(".operator-notice[data-tone=success]")).toHaveCount(0);
});

test("a signed-in owner can reach Review when Home has counts but no private preview", async ({ page }) => {
  const ownerKey = process.env.JOBSIFT_OWNER_TEST_KEY;
  test.skip(process.env.NEXT_PUBLIC_JOBSIFT_OPERATOR !== "1" || !ownerKey,
    "Run with the production operator routes and a disposable owner key.");
  await page.route("**/api/control/status**", (route) => route.fulfill({ json: {
    data: {
      control_ready: true,
      inventory: { name: "Sourcing", state: "disabled_manually", runs: [] },
      delivery: { name: "Delivery", state: "active", runs: [] },
      operator_snapshot: { complete: true, truncated: false, state_error: null, profiles: [{
        profile_id: "0123456789abcdef", profile_status: "paused", delivery_mode: "review",
        operator_managed: true, client_name: "Private test client", destination_name: "Private test Sheet",
        batch_id: "01234567-89ab-5cde-8fab-0123456789ab", batch_status: "prepared",
        selected_count: 1, shortfall: 0, delivered_today: 2, daily_quota: 1,
        pending_items: [], pending_items_truncated: false, recovery_required: false,
      }] },
    },
  } }));
  await page.goto("/operations");
  await expect(page).toHaveURL(/\/owner-login/);
  await page.getByLabel("Owner access key").fill(ownerKey!);
  await page.getByRole("button", { name: "Unlock JobSift" }).click();
  await expect(page).toHaveURL(/\/dashboard/);
  await expect(page.getByRole("heading", { name: "1 job is waiting for approval" })).toBeVisible();
  await expect(page.getByRole("link", { name: "Open job" })).toHaveCount(0);
  await page.getByRole("link", { name: "Open full Review" }).click();
  await expect(page).toHaveURL(/\/review\/?$/);
  await expect(page.getByRole("heading", { name: "Review", level: 1 })).toBeVisible();
});

test("owner client settings target exactly the chosen verified client and never pretend a write succeeded", async ({ page }) => {
  const key = process.env.JOBSIFT_OWNER_TEST_KEY;
  test.skip(process.env.NEXT_PUBLIC_JOBSIFT_OPERATOR !== "1" || !key, "Uses disposable owner credentials.");
  const payloads: Record<string, string>[] = [];
  const profile = {
    profile_id: "0123456789abcdef", profile_status: "active", delivery_mode: "review", daily_quota: 20,
    operator_managed: true, client_name: "Fictional client", destination_name: "Fictional sheet", sheet_status: "ready",
    delivered_today: 0, batch_id: null, batch_status: null, selected_count: null, pending_items: [], pending_items_truncated: false,
    recovery_required: false, control_capability: "fictional-capability", sheet_handle: null,
  };
  let canonicalOnly = false;
  await page.route("**/api/control/status**", route => route.fulfill({json:{data:{
    control_ready: !canonicalOnly, inventory:{name:"Sourcing",state:"disabled_manually",runs:[]},
    delivery:{name:"Delivery",state:"active",runs:[]},
    ...(canonicalOnly ? {canonical_display_only:true, canonical_profile_display:{kind:"canonical_profile_display",catalogue_complete:false,controls_available:false,observed_at:"2026-12-28T07:00:00Z",profile:{...profile}}} : {}),
    operator_snapshot:{complete:!canonicalOnly,truncated:canonicalOnly,profiles:canonicalOnly?[]:[profile],state_error:null,run:null},
  }}}));
  await page.route("**/api/control/dispatch", route => {
    payloads.push(route.request().postDataJSON());
    return route.fulfill({status:503,json:{error:{code:"CONTROL_ADMISSION_HELD",message:"Read-only canonical client display is active. Live controls stay locked."}}});
  });
  await page.goto("/clients");
  await page.getByLabel("Owner access key").fill(key!);
  await page.getByRole("button", {name:"Unlock JobSift"}).click();
  await expect(page).toHaveURL(/\/dashboard/);
  await page.getByRole("navigation",{name:"Primary navigation"}).getByRole("link",{name:"Sheets"}).click();
  const card = page.locator("article.client-card").filter({has:page.getByRole("heading",{name:"Fictional client"})});
  await expect(card).toBeVisible();
  await card.getByText("Client settings",{exact:true}).click();
  const limit = card.getByLabel("Daily job limit");
  await expect(limit).toHaveValue("20");
  await limit.fill("30");
  await card.getByRole("button",{name:"Save limit"}).click();
  await expect.poll(()=>payloads.length).toBe(1);
  expect(payloads[0]).toMatchObject({command:"client-control",operation:"set-quota",profile_id:profile.profile_id,profile_capability:profile.control_capability,daily_quota:"30"});
  await expect(page.getByText("Read-only canonical client display is active. Live controls stay locked.", { exact: true })).toBeVisible();
  const rejectedId = payloads[0].control_request_id;
  expect(rejectedId).toMatch(/^[0-9a-f-]{36}$/i);
  await expect.poll(() => page.evaluate(id => localStorage.getItem("jobsift:unconfirmed-dispatch:v1:" + id), rejectedId)).toBeNull();
  expect(payloads.length).toBe(1);
  await card.getByLabel("Delivery mode").selectOption("auto");
  await expect(card.getByRole("button", {name:"Save mode"})).toBeEnabled();
  await card.getByRole("button",{name:"Save mode"}).click();
  await expect(page.getByRole("dialog").getByText("Enable automatic delivery?",{exact:true})).toBeVisible();
  expect(payloads.length).toBe(1);
  await page.getByRole("dialog").getByRole("button",{name:"Cancel"}).click();
  expect(payloads.length).toBe(1);
  canonicalOnly = true;
  await page.reload();
  await expect(page.getByText("Read-only",{exact:true})).toBeVisible();
  await expect(page.getByText("Client settings",{exact:true})).toHaveCount(0);
  expect(payloads.length).toBe(1);
});

test("signed connection guidance explains unavailable commands and retries read-only", async ({ page }, testInfo) => {
  test.skip(process.env.NEXT_PUBLIC_JOBSIFT_OPERATOR !== "1", "Runs on the signed operator UI.");
  const ownerTestKey = process.env.JOBSIFT_OWNER_TEST_KEY;
  expect(ownerTestKey).toMatch(/^[A-Za-z0-9_-]{43}$/);
  let commandReady = false;
  let complete = false;
  let error = false;
  let statusReads = 0;
  let dispatches = 0;
  await page.route("**/api/control/status**", route => {
    statusReads++;
    return route.fulfill({ status: error ? 503 : 200, contentType: "application/json", body: JSON.stringify(error ? { error: { message: "Status temporarily unavailable" } } : { data: {
      control_ready: commandReady, source_runtime: { ready: false, request: null },
      inventory: { name: "Sourcing", state: "active", url: "https://example.com", runs: [] },
      delivery: { name: "Delivery", state: "active", url: "https://example.com", runs: [] },
      operator_snapshot: { complete, truncated: false, observed_at: null, control_request_id: null, confirmed_control_request_id: null, state_error: null, run: null, profiles: [] },
    } }) });
  });
  await page.route("**/api/control/dispatch**", route => { dispatches++; return route.abort(); });
  await page.setViewportSize({ width: 360, height: 800 });
  await page.goto("/");
  await page.getByLabel("Owner access key").fill(ownerTestKey!);
  await page.getByRole("button", { name: "Unlock JobSift" }).click();
  await expect(page.getByRole("heading", { name: "Manual controls unavailable" })).toBeVisible();
  await page.getByRole("navigation", { name: "Primary navigation" }).getByRole("link", { name: "Search" }).click();
  await expect(page.getByRole("button", { name: "Run inventory refresh" })).toBeDisabled();
  await expect(page.getByText("Manual inventory search is unavailable until the connection is confirmed.")).toBeVisible();
  await page.locator(".operations-primary-action").getByRole("link", { name: "Check connection" }).click();
  await expect(page).toHaveURL(/\/settings#client-state-recovery$/);
  const connection = page.locator("#client-state-recovery");
  await expect(connection.getByRole("heading", { name: "Connection & recovery" })).toBeVisible();
  await expect(connection.getByText("Schedule enabled", { exact: true })).toBeVisible();
  await expect(connection.getByText("Unavailable", { exact: true })).toBeVisible();
  await expect(connection.getByText(/Do not create duplicate Sheets or clients/)).toBeVisible();
  await expect(connection.getByRole("button", { name: "Request client snapshot" })).toHaveCount(0);
  const resourceProtection = page.locator("#source-readiness .section-block").filter({ has: page.getByRole("heading", { name: "Resource protection", exact: true }) });
  await expect(resourceProtection.getByText(/cannot verify current usage or readiness/)).toBeVisible();
  const neonLink = resourceProtection.getByRole("link", { name: "Open Neon usage" });
  await expect(neonLink).toHaveAttribute("href", "https://console.neon.tech/app/projects");
  await expect(neonLink).toHaveAttribute("target", "_blank");
  await expect(neonLink).toHaveAttribute("rel", "noopener noreferrer");
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(361);
  if (process.env.JOBSIFT_UI_EVIDENCE === "1") await connection.screenshot({ path: testInfo.outputPath("connection-mobile.png") });
  const readsBefore = statusReads;
  commandReady = true;
  await connection.getByRole("button", {name:"Check connection again"}).click();
  await expect(connection.getByText("Available", { exact: true })).toBeVisible();
  expect(statusReads).toBeGreaterThan(readsBefore);
  await connection.getByText("Request a fresh client report", { exact: true }).click();
  await expect(connection.getByRole("button", { name: "Request client snapshot" })).toBeEnabled();
  complete = true;
  await connection.getByRole("button", {name:"Check connection again"}).click();
  await expect(connection.getByText("Latest report confirmed", {exact:true})).toBeVisible();
  await expect(connection.getByRole("link", {name:"Open Sheets"})).toHaveAttribute("href", "/clients");
  error = true;
  await connection.getByRole("button", {name:"Check connection again"}).click();
  await expect(connection.getByText("Unknown", {exact:true})).toHaveCount(2);
  await expect(connection.getByRole("button", { name: "Request client snapshot" })).toHaveCount(0);
  await expect(connection.getByRole("link", {name:"Open Sheets"})).toHaveCount(0);
  const retry = connection.getByRole("button", {name:"Check connection again"});
  expect((await retry.boundingBox())?.height ?? 0).toBeGreaterThanOrEqual(44);
  error = false;
  commandReady = false;
  complete = false;
  await retry.focus();
  await retry.press("Enter");
  await expect(connection.getByText("Unavailable", {exact:true})).toBeVisible();
  await page.getByRole("combobox", {name:"Theme", exact:true}).selectOption("dark");
  await expect(page.locator("html")).toHaveAttribute("data-theme", "dark");
  if (process.env.JOBSIFT_UI_EVIDENCE === "1") await connection.screenshot({path: testInfo.outputPath("connection-mobile-dark.png")});
  await page.setViewportSize({width:1440,height:900});
  await expect(connection.getByRole("button", {name:"Check connection again"})).toBeVisible();
  expect(dispatches).toBe(0);
});
