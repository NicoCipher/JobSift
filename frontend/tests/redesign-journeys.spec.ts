import { expect, test } from "@playwright/test";

const MOCK_NOW = "2026-12-25T14:20:00Z";

function statusPayload(overrides: {
  control_ready?: boolean;
  inventory_state?: string;
  inventory_runs?: unknown[];
  delivery_runs?: unknown[];
  complete?: boolean;
  truncated?: boolean;
  state_error?: string | null;
  profiles?: unknown[];
  run?: unknown;
  source_runtime?: { ready: boolean; request: null };
}) {
  return {
    data: {
      control_ready: overrides.control_ready ?? true,
      source_runtime: overrides.source_runtime,
      inventory: {
        name: "Sourcing",
        state: overrides.inventory_state ?? "active",
        url: "https://github.com/example/actions",
        runs: overrides.inventory_runs ?? [],
      },
      delivery: {
        name: "Delivery",
        state: "active",
        url: "https://github.com/example/actions",
        runs: overrides.delivery_runs ?? [],
      },
      operator_snapshot: {
        complete: overrides.complete ?? true,
        observed_at: overrides.complete === false ? null : MOCK_NOW,
        control_request_id: null,
        confirmed_control_request_id: null,
        state_error: overrides.state_error ?? null,
        run: overrides.run ?? null,
        truncated: overrides.truncated ?? false,
        profiles: overrides.profiles ?? [],
      },
    },
  };
}

function sampleProfiles() {
  return [
    {
      action: "status",
      profile_id: "1111111111111111",
      profile_status: "active",
      delivery_mode: "auto",
      daily_quota: 100,
      sheet_status: "ready",
      delivered_today: 42,
      batch_id: null,
      batch_status: null,
      requested_quota: null,
      selected_count: null,
      shortfall: null,
      fresh_eligible_employers: 18,
      match_eligible_postings: 42,
      needs_review_postings: 2,
      selection_eligible_postings: 42,
      stale_posting_suppressed_groups: 5,
      company_cap_suppressed_groups: 3,
      pending_items: [],
      pending_items_truncated: false,
      recovery_required: false,
      client_funnel: {
        overall: {
          retained_evaluated: 340,
          retained_confirmed_matches: 42,
          retained_needs_review_matches: 2,
          retained_rejected: 296,
          fresh_0_24h: 120,
          title_matched_0_24h: 64,
          target_market_survived_0_24h: 50,
          remote_survived_0_24h: 44,
          other_rules_survived_0_24h: 42,
          confirmed_matches_0_24h: 42,
          needs_review_matches_0_24h: 2,
        },
        age_buckets: { age_0_24h: 42, age_24_48h: 9, age_48_72h: 4 },
        delivery: {
          previously_delivered_groups: 18,
          duplicate_postings_collapsed: 14,
          historically_suppressed_groups: 6,
        },
      },
      operator_managed: true,
      client_name: "Demo Engineer US",
      destination_name: "Demo Remote US Sheet",
      sheet_handle: null,
      control_capability: null,
    },
    {
      action: "status",
      profile_id: "2222222222222222",
      profile_status: "active",
      delivery_mode: "review",
      daily_quota: 50,
      sheet_status: "ready",
      delivered_today: 12,
      batch_id: "demo-batch-001",
      batch_status: "prepared",
      requested_quota: 50,
      selected_count: 2,
      shortfall: 48,
      fresh_eligible_employers: 2,
      match_eligible_postings: 2,
      needs_review_postings: 1,
      selection_eligible_postings: 2,
      stale_posting_suppressed_groups: 1,
      company_cap_suppressed_groups: 0,
      pending_items: [
        {
          ordinal: 0,
          title: "Senior Backend Engineer",
          company: "Example Cloud Inc",
          link: "https://example.com/jobs/backend-1",
          platform: "greenhouse",
        },
      ],
      pending_items_truncated: false,
      recovery_required: false,
      client_funnel: null,
      operator_managed: true,
      client_name: "Demo Engineer EU",
      destination_name: "Demo Remote EU Sheet",
      sheet_handle: null,
      control_capability: null,
    },
    {
      action: "status",
      profile_id: "3333333333333333",
      profile_status: "paused",
      delivery_mode: "review",
      daily_quota: 50,
      sheet_status: "disabled",
      delivered_today: 0,
      batch_id: null,
      batch_status: null,
      requested_quota: null,
      selected_count: null,
      shortfall: null,
      fresh_eligible_employers: 0,
      match_eligible_postings: 0,
      needs_review_postings: 0,
      selection_eligible_postings: 0,
      stale_posting_suppressed_groups: 0,
      company_cap_suppressed_groups: 0,
      pending_items: [],
      pending_items_truncated: false,
      recovery_required: false,
      client_funnel: null,
      operator_managed: true,
      client_name: "Demo Infra Both",
      destination_name: "Demo Infra Sheet",
      sheet_handle: null,
      control_capability: null,
    },
  ];
}

test("Search shows honest pipeline, 4 indexes + 12 ATSs, and 4.0 GB Neon ceiling unknown state", async ({ page }) => {
  test.skip(process.env.NEXT_PUBLIC_JOBSIFT_OPERATOR === "1", "Runs in isolated fixture mode.");
  let statusUnavailable = false;
  await page.route("**/api/control/status**", (route) =>
    route.fulfill({
      status: statusUnavailable ? 503 : 200,
      contentType: "application/json",
      body: JSON.stringify(statusUnavailable ? {error:{message:"Status unavailable"}} : statusPayload({ profiles: [sampleProfiles()[0]] })),
    }),
  );
  await page.goto("/operations");
  await expect(page.getByLabel("JobSift sourcing pipeline")).toBeVisible();
  await expect(page.getByText("Monthly Neon transfer", { exact: true })).toBeVisible();
  await expect(page.getByText(/4\.0 GB ceiling · 1\.0 GB reserve of 5 GB/)).toBeVisible();
  await expect(page.getByText("Unknown").first()).toBeVisible();

  const sources = page.locator(".js-source-disclosure");
  await expect(sources).not.toHaveAttribute("open", "");
  await sources.locator("summary").click();
  await expect(sources.getByText("Headcount Labs")).toBeVisible();
  await expect(sources.getByText("Greenhouse")).toBeVisible();
  await expect(sources.getByText("Workable")).toBeVisible();
  await expect(sources.getByText("Gem")).toBeVisible();
  await expect(sources.locator(".js-source-tile[data-state=not_reported]")).toHaveCount(16);
  await expect(sources.getByText(/catalogue, not a list of active or healthy sources/)).toBeVisible();
  await expect(sources.getByText(/offline \/ gated/i)).toHaveCount(0);
  await expect(sources.getByText("Schedule enabled",{exact:true})).toBeVisible();
  statusUnavailable = true;
  await page.locator(".operator-driving-home").getByRole("button",{name:"Refresh status"}).click();
  await expect(sources.getByText("Unknown",{exact:true})).toBeVisible();
  await expect(sources.getByText("Schedule enabled",{exact:true})).toHaveCount(0);
});

test("Running workflow guards against redundant manual sourcing dispatch", async ({ page }) => {
  test.skip(process.env.NEXT_PUBLIC_JOBSIFT_OPERATOR === "1", "Runs in isolated fixture mode.");
  await page.route("**/api/control/status**", (route) =>
    route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify(
        statusPayload({
          profiles: [sampleProfiles()[0]],
          inventory_runs: [
            {
              id: 42,
              run_number: 42,
              event: "schedule",
              status: "in_progress",
              conclusion: null,
              created_at: MOCK_NOW,
              updated_at: MOCK_NOW,
              url: "https://example.com/run/42",
              head_sha: "abcdef123456",
            },
          ],
        }),
      ),
    }),
  );
  await page.goto("/operations");
  await expect(page.locator("#driving-home-title")).toContainText("Sourcing run #42 is in progress");
  await expect(page.getByText(/ETA is not reported/)).toBeVisible();
  await page.locator("#manual-controls > summary").click();
  await expect(page.getByRole("button", { name: "Equivalent search already active" })).toBeDisabled();
});

test("Review separates verified-ready from held jobs and supports copying links", async ({ page }) => {
  test.skip(process.env.NEXT_PUBLIC_JOBSIFT_OPERATOR === "1", "Runs in isolated fixture mode.");
  const reqId = "12345678-1234-4123-8123-123456789abc";
  await page.route("**/api/control/status**", (route) =>
    route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify(statusPayload({ profiles: [sampleProfiles()[1]] })),
    }),
  );
  await page.route("**/api/control/review**", (route) => {
    if (route.request().method() === "POST") {
      return route.fulfill({
        status: 202,
        contentType: "application/json",
        body: JSON.stringify({ data: { control_request_id: reqId } }),
      });
    }
    return route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        data: {
          state: "ready",
          review: {
            observed_at: MOCK_NOW,
            profile_id: "2222222222222222",
            batch_id: "demo-batch-001",
            generation_id: "gen-1",
            batch_status: "prepared",
            selected_count: 2,
            requested_quota: 50,
            freshness_limit_hours: 72,
            safe_to_release: false,
            recovery_required: false,
            error: null,
            items: [
              {
                ordinal: 0,
                title: "Senior Backend Engineer",
                company: "Example Cloud Inc",
                application_link: "https://example.com/jobs/backend-1",
                source: "greenhouse",
                posted_at: MOCK_NOW,
                age_hours: 4,
                location: "Remote · Europe",
                remote_status: "remote",
                decision: "strong_match",
                matched_reasons: ["remote_europe_verified", "software_engineering_title"],
                review_reasons: [],
                evidence_verified: true,
                release_ready: true,
                warnings: [],
              },
              {
                ordinal: 1,
                title: "Platform Engineer",
                company: "Example Data Ltd",
                application_link: "https://example.com/jobs/platform-2",
                source: "ashby",
                posted_at: null,
                age_hours: null,
                location: "Location unclear",
                remote_status: "unknown",
                decision: "needs_review",
                matched_reasons: ["software_engineering_title"],
                review_reasons: ["publication_date_missing"],
                evidence_verified: false,
                release_ready: false,
                warnings: ["Posting age could not be confirmed within 72 hours."],
              },
            ],
          },
        },
      }),
    });
  });

  await page.goto("/review");
  await page.getByRole("button", { name: "Load jobs to review" }).click();
  await expect(page.getByRole("button", { name: "Ready (1)" })).toBeVisible();
  await expect(page.getByRole("button", { name: "Held (1)" })).toBeVisible();
  await expect(page.getByRole("button", { name: "Exclude held jobs" })).toBeVisible();
  await expect(page.getByText("38 remaining in today's allowance")).toBeVisible();
  await expect(page.getByRole("button", { name: "Copy link" }).first()).toBeVisible();

  await page.getByRole("button", { name: "Held (1)" }).click();
  await expect(page.getByText("Platform Engineer")).toBeVisible();
  await expect(page.getByText("Senior Backend Engineer")).toBeHidden();
  const heldOrder = await page.locator(".js-review-row.is-held").evaluate((el) => {
    const warn = el.querySelector(".js-hold-panel");
    const why = el.querySelector(".review-why");
    return Boolean(warn && why && (warn.compareDocumentPosition(why) & Node.DOCUMENT_POSITION_FOLLOWING));
  });
  expect(heldOrder).toBe(true);
});

test("Sheets summary and cards stay readable without horizontal overflow on 390px and 320px", async ({ page }) => {
  test.skip(process.env.NEXT_PUBLIC_JOBSIFT_OPERATOR === "1", "Runs in isolated fixture mode.");
  await page.route("**/api/control/status**", (route) =>
    route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify(statusPayload({ profiles: sampleProfiles() })),
    }),
  );
  for (const width of [390, 320]) {
    await page.setViewportSize({ width, height: 844 });
    await page.goto("/clients");
    await expect(page.getByRole("heading", { name: /Connected Sheets \(\d+\)/ })).toBeVisible();
    await expect(page.getByRole("heading", { name: "Demo Engineer US" })).toBeVisible();
    await expect(page.getByRole("heading", { name: "Demo Engineer EU" })).toBeVisible();
    await expect(page.getByRole("heading", { name: "Demo Infra Both" })).toBeVisible();
    const scrollWidth = await page.evaluate(() => document.documentElement.scrollWidth);
    expect(scrollWidth).toBeLessThanOrEqual(width + 1);
  }
});


test("The schedule, protected search readiness, and delivery cap are separate facts", async ({ page }) => {
  test.skip(process.env.NEXT_PUBLIC_JOBSIFT_OPERATOR === "1", "Runs in isolated fixture mode.");
  const profile = { ...sampleProfiles()[0], delivered_today: 108, daily_quota: 100 };
  let complete = true;
  let dispatches = 0;
  await page.route("**/api/control/status**", route => route.fulfill({
    status: 200, contentType: "application/json",
    body: JSON.stringify(statusPayload({ profiles: [profile], complete,
      inventory_state: "active", source_runtime: { ready: false, request: null } })),
  }));
  await page.route("**/api/control/dispatch**", route => { dispatches++; return route.abort(); });
  await page.setViewportSize({ width: 360, height: 800 });
  await page.goto("/operations");
  const home = page.locator(".operator-driving-home");
  await expect(home.getByRole("heading", { name: "No batches waiting" })).toBeVisible();
  await expect(home.getByText(/a new search or delivery is not confirmed/)).toBeVisible();
  await expect(home.getByText("Links counted in report", { exact: true })).toBeVisible();
  await expect(home.locator(".operator-driving-metrics dd")).toHaveText(["1", "108", "0"]);
  const usage = home.getByRole("progressbar", { name: "Reported cap usage" });
  await expect(usage).toHaveAttribute("aria-valuemax", "100");
  await expect(usage).toHaveAttribute("aria-valuenow", "100");
  await expect(usage).toHaveAttribute("aria-valuetext", "108 links counted toward a cap of 100");
  await expect(page.getByText(/108% of daily cap in the latest report/)).toBeVisible();
  const manual = page.locator("#manual-controls");
  if (await manual.locator("summary").first().isVisible() && await manual.evaluate(el => el.tagName === "DETAILS" && !(el as HTMLDetailsElement).open)) {
    await manual.locator("summary").first().click();
  }
  await expect(page.getByText("Inventory schedule: Enabled", { exact: true })).toBeVisible();
  await expect(page.getByText(/Protected US search is unavailable/)).toBeVisible();
  await expect(page.getByRole("button", { name: "Source now" })).toHaveCount(0);
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(361);
  await page.goto("/clients");
  await expect(page.locator(".js-sheets-metrics").getByText("Links counted in report")).toBeVisible();
  await expect(page.getByText(/Counted links include observed rows and delivered batches/)).toBeVisible();
  await expect(page.locator(".js-sheet-row").getByText("108 counted in report", { exact: true })).toBeVisible();
  complete = false;
  await page.goto("/operations");
  await expect(home.getByRole("heading", { name: "Waiting for a verified update" })).toBeVisible();
  await expect(usage).not.toHaveAttribute("aria-valuenow", /.+/);
  await expect(usage).toHaveAttribute("aria-valuetext", "Reported cap usage unknown");
  await expect(home.locator(".operator-driving-metrics dd")).toHaveText(["—", "—", "—"]);
  expect(dispatches).toBe(0);
});

test("Held protected source remains a fixed workflow link with no live dispatch", async ({ page }) => {
  test.skip(process.env.NEXT_PUBLIC_JOBSIFT_OPERATOR === "1", "Runs in isolated fixture mode.");
  let dispatches = 0;
  await page.route("**/api/control/status**", route => route.fulfill({
    status: 200, contentType: "application/json",
    body: JSON.stringify(statusPayload({ control_ready: false, inventory_state: "disabled_manually", source_runtime: { ready: false, request: null } })),
  }));
  await page.route("**/api/control/dispatch**", route => { dispatches++; return route.abort(); });
  await page.goto("/operations");
  await page.setViewportSize({ width: 360, height: 800 });
  const manual = page.locator("#manual-controls");
  if (await manual.locator("summary").first().isVisible() && await manual.evaluate(el => el.tagName === "DETAILS" && !(el as HTMLDetailsElement).open)) {
    await manual.locator("summary").first().click();
  }
  const protectedSearch = page.getByRole("region", { name: "Protected US search" });
  await expect(protectedSearch.getByText("Protected US search", { exact: true })).toBeVisible();
  const link = protectedSearch.getByRole("link", { name: "View source workflow" });
  await expect(link).toHaveAttribute("href", "https://github.com/NicoCipher/JobSift/actions/workflows/refresh-live-inventory.yml");
  await expect(link).toHaveAttribute("rel", "noopener noreferrer");
  await expect(link).toHaveAttribute("target", "_blank");
  await expect(protectedSearch.getByText(/Protected US search is unavailable/)).toBeVisible();
  await expect(protectedSearch.getByRole("button", { name: "Source now" })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Run inventory refresh" })).toBeDisabled();
  await page.context().route("https://github.com/NicoCipher/JobSift/actions/workflows/refresh-live-inventory.yml", route =>
    route.fulfill({ status: 200, contentType: "text/html", body: "<h1>Protected workflow fixture</h1>" }),
  );
  const popup = page.waitForEvent("popup");
  await link.click();
  const newPage = await popup;
  await expect(newPage.getByRole("heading", { name: "Protected workflow fixture" })).toBeVisible();
  await newPage.close();
  expect(dispatches).toBe(0);
  const width = await page.evaluate(() => ({ scroll: document.documentElement.scrollWidth, client: document.documentElement.clientWidth }));
  expect(width.scroll).toBeLessThanOrEqual(width.client);
});


test("Ready standing source uses one correlated source-only request, not legacy inventory", async ({ page }) => {
  test.skip(process.env.NEXT_PUBLIC_JOBSIFT_OPERATOR === "1", "Runs in isolated fixture mode.");
  const dispatches: unknown[] = [];
  await page.route("**/api/control/status**", route => route.fulfill({
    status: 200, contentType: "application/json",
    body: JSON.stringify(statusPayload({ control_ready: false, inventory_state: "active", source_runtime: { ready: true, request: null } })),
  }));
  await page.route("**/api/control/dispatch**", route => {
    dispatches.push(route.request().postDataJSON());
    return route.fulfill({
      status: 409, contentType: "application/json",
      body: JSON.stringify({ error: { code: "SOURCE_HOUR_ALREADY_STARTED", message: "This source hour is already recorded." } }),
    });
  });
  await page.goto("/operations");
  const manual = page.locator("#manual-controls");
  if (await manual.locator("summary").first().isVisible() && await manual.evaluate(el => el.tagName === "DETAILS" && !(el as HTMLDetailsElement).open)) {
    await manual.locator("summary").first().click();
  }
  const protectedSearch = page.getByRole("region", { name: "Protected US search" });
  await expect(page.getByRole("heading", { name: "Client controls are unavailable" })).toBeVisible();
  expect(await protectedSearch.evaluate(element => Boolean(element.compareDocumentPosition(document.querySelector(".operations-primary-action")!) & Node.DOCUMENT_POSITION_FOLLOWING))).toBe(true);
  const source = protectedSearch.getByRole("button", { name: "Source now", exact: true });
  await expect(source).toBeEnabled();
  await expect(page.getByRole("button", { name: "Run inventory refresh" })).toBeDisabled();
  await source.click();
  await expect(page.getByText("This source hour is already recorded.")).toBeVisible();
  expect(dispatches).toEqual([{ command: "source-now", control_request_id: expect.stringMatching(/^[0-9a-f-]{36}$/i) }]);
});
