import { test, expect } from "@playwright/test";
import sodium from "libsodium-wrappers";
import {
  encryptGithubActionSecret,
  InvalidGithubActionsPublicKeyError,
} from "../lib/github-secret";
import {
  canonicalTimeZone,
  validBatchId,
  validGenerationId,
  validRemovedOrdinals,
} from "../lib/control-validation";
import {
  issueOperatorCapability,
  verifyOperatorCapability,
} from "../lib/operator-capability";
import { issueSheetHandle, readSheetHandle } from "../lib/sheet-handle";
import { isOperatorProfileAllowed, parseOperatorProfiles } from "../lib/operator-profiles";
import {
  describeProvisioningSyncFailure,
  ProvisioningSyncError,
} from "../lib/provisioning-sync-error";

test("onboarding secret-sync diagnostics identify the failing GitHub stage safely", () => {
  const writeDenied = describeProvisioningSyncFailure(
    new ProvisioningSyncError("GITHUB_SECRET_WRITE_FAILED", 403),
  );
  expect(writeDenied).toMatchObject({
    code: "GITHUB_SECRET_WRITE_FAILED",
    stage: "secret_write",
    httpStatus: 403,
  });
  expect(writeDenied.message).toContain("HTTP 403");
  expect(writeDenied.message).not.toContain("encrypted_value");

  const publicKeyDenied = describeProvisioningSyncFailure(
    new ProvisioningSyncError("GITHUB_PUBLIC_KEY_REQUEST_FAILED", 401),
  );
  expect(publicKeyDenied).toMatchObject({
    code: "GITHUB_PUBLIC_KEY_REQUEST_FAILED",
    stage: "public_key_fetch",
    httpStatus: 401,
  });
  expect(publicKeyDenied.message).toContain("HTTP 401");

  const malformedPublicKey = describeProvisioningSyncFailure(
    new ProvisioningSyncError("GITHUB_PUBLIC_KEY_RESPONSE_INVALID"),
  );
  expect(malformedPublicKey).toMatchObject({
    code: "GITHUB_PUBLIC_KEY_RESPONSE_INVALID",
    stage: "public_key_validation",
  });

  const invalidKey = describeProvisioningSyncFailure(
    new ProvisioningSyncError("PROVISIONING_KEY_INVALID"),
  );
  expect(invalidKey).toMatchObject({
    code: "PROVISIONING_KEY_INVALID",
    stage: "provisioning_key_validation",
  });
  expect(invalidKey.message).toContain("JOBSIFT_PROVISIONING_KEY");

  const unexpected = describeProvisioningSyncFailure(new Error("sensitive detail"));
  expect(unexpected).toMatchObject({
    code: "GITHUB_SYNC_UNEXPECTED",
    stage: "unknown",
  });
  expect(unexpected.message).not.toContain("sensitive detail");
});


test("GitHub provisioning secrets are encrypted with libsodium sealed boxes", async () => {
  await sodium.ready;
  const keypair = sodium.crypto_box_keypair();
  const publicKey = sodium.to_base64(
    keypair.publicKey,
    sodium.base64_variants.ORIGINAL,
  );
  const encrypted = await encryptGithubActionSecret(
    "test-provisioning-secret",
    publicKey,
  );
  const opened = sodium.crypto_box_seal_open(
    sodium.from_base64(encrypted, sodium.base64_variants.ORIGINAL),
    keypair.publicKey,
    keypair.privateKey,
  );
  expect(sodium.to_string(opened)).toBe("test-provisioning-secret");

  await expect(
    encryptGithubActionSecret("test", "not-valid-base64!"),
  ).rejects.toBeInstanceOf(InvalidGithubActionsPublicKeyError);
  await expect(
    encryptGithubActionSecret(
      "test",
      sodium.to_base64(new Uint8Array(8), sodium.base64_variants.ORIGINAL),
    ),
  ).rejects.toBeInstanceOf(InvalidGithubActionsPublicKeyError);
});

test("Jobs opens and closes with Enter/Esc, restores focus, and guards typing", async ({
  page,
}) => {
  await page.goto("/jobs");
  const rows = page.locator(".jobs-table .job-link");
  await expect(rows).toHaveCount(40);
  await rows.first().focus();
  await page.keyboard.press("k");
  await expect(rows.first()).toBeFocused();
  await page.keyboard.press("j");
  await expect(rows.nth(1)).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(page.locator("#detail-title")).toBeFocused();
  await expect(
    page.getByRole("heading", { name: "Why it matched" }),
  ).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(page.locator(".detail")).toHaveCount(0);
  await expect(rows.nth(1)).toBeFocused();
  await page.keyboard.press("/");
  const search = page.getByRole("searchbox");
  await expect(search).toBeFocused();
  await page.keyboard.type("jk");
  await expect(search).toHaveValue("jk");
  await expect(search).toBeFocused();
});
test("fixture search, filters, empty state, and cursor pagination work", async ({
  page,
}) => {
  await page.goto("/jobs");
  await expect(page.locator(".jobs-table tbody tr")).toHaveCount(40);
  await page.getByRole("button", { name: "Next", exact: true }).click();
  await expect(page.locator(".jobs-table tbody tr")).toHaveCount(4);
  await page.getByRole("button", { name: "Previous", exact: true }).click();
  await expect(page.locator(".jobs-table tbody tr")).toHaveCount(40);
  await page.getByRole("button", { name: "Filters", exact: true }).click();
  await page
    .getByRole("combobox", { name: "Match decision", exact: true })
    .selectOption("needs_review");
  await page.getByRole("button", { name: "Apply filters" }).click();
  await expect(page.locator(".jobs-table tbody tr")).toHaveCount(4);
  await page.locator(".jobs-table .job-link").first().click();
  await expect(
    page.getByRole("heading", { name: "Why it needs review" }),
  ).toBeVisible();
  await page.getByRole("button", { name: "Close detail" }).click();
  await page.getByRole("searchbox").fill("nonexistent-example");
  await page.getByRole("button", { name: "Search", exact: true }).click();
  await expect(
    page.getByRole("heading", { name: "No groups match these filters" }),
  ).toBeVisible();
  await page
    .getByRole("button", { name: "Clear filters", exact: true })
    .first()
    .click();
  await expect(page.locator(".jobs-table tbody tr")).toHaveCount(40);
});
test("read-only capabilities expose no mutation controls and URLs keep their kind", async ({
  page,
}) => {
  await page.goto("/jobs");
  const rows = page.locator(".jobs-table .job-link");
  await rows.first().click();
  await expect(
    page.getByRole("link", { name: /Open application/ }),
  ).toHaveAttribute("rel", "noopener noreferrer");
  await page.getByRole("button", { name: "Close detail" }).click();
  await rows.nth(1).click();
  await expect(page.getByRole("link", { name: /Open listing/ })).toBeVisible();
  await expect(
    page.getByText(
      "Previously delivered to Example delivery destination on Sep 8, 2026.",
    ),
  ).toBeVisible();
  await page.getByRole("button", { name: "Close detail" }).click();
  await rows.nth(2).click();
  await expect(
    page.getByText("Application URL unavailable", { exact: true }),
  ).toBeVisible();
  for (const route of ["/jobs", "/briefs", "/runs", "/settings"]) {
    await page.goto(route);
    await expect(
      page.getByRole("button", {
        name: /^(Start run|Retry run|Cancel run|Edit outcome|Applied|Not Applied|Create brief revision|Activate brief|Manage client)$/i,
      }),
    ).toHaveCount(0);
  }
});
test("operations control fails closed without server command credentials", async ({ page }) => {
  await page.goto("/operations");
  // Technical controls stay hidden during normal use; open them explicitly
  // for legacy backend-control regression coverage.
  await page.locator("#manual-controls > summary").click();
  await expect(page.getByRole("heading", { name: "Search", exact: true })).toBeVisible();
  await expect(page.locator(".operator-driving-home")).toBeVisible();
  await expect(page.getByRole("heading", { name: "Find Jobs" })).toBeVisible();
  await expect(page.getByRole("heading", { name: "Clients & Sheets" })).toBeVisible();
  await expect(page.getByRole("heading", { name: "System Status" })).toBeVisible();
  await expect(page.getByRole("button", { name: "Run inventory refresh" })).toBeDisabled();

  await page.getByText("Advanced sourcing controls", { exact: true }).click();
  await expect(
    page.getByRole("combobox", { name: "Yield-aware bonus targets" }),
  ).toBeDisabled();
  await expect(page.getByRole("button", { name: "Pause automatic sourcing" })).toBeDisabled();
  await expect(page.getByRole("button", { name: "Resume automatic sourcing" })).toBeDisabled();
  await expect(page.getByRole("button", { name: "Run custom sourcing" })).toBeDisabled();

  await expect(page.getByRole("button", { name: "Check Sheet" })).toBeDisabled();
  await expect(page.getByRole("button", { name: "Disable Sheet" })).toBeDisabled();
  await expect(page.getByRole("button", { name: "Re-enable Sheet" })).toBeDisabled();
  await expect(page.getByRole("button", { name: "Check status" })).toBeDisabled();
});

test("control validation canonicalizes timezones and generated batch IDs", () => {
  expect(canonicalTimeZone("america/new_york")).toBe("America/New_York");
  expect(canonicalTimeZone(" Africa/Lagos ")).toBe("Africa/Lagos");
  expect(canonicalTimeZone("\"; echo pwned; #")).toBeNull();
  expect(validBatchId("01234567-89ab-5cde-8fab-0123456789ab")).toBe(true);
  expect(validBatchId("\"; echo pwned; #")).toBe(false);
  expect(validGenerationId("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")).toBe(true);
  expect(validGenerationId("01234567-89ab-5cde-8fab-0123456789ab")).toBe(false);
  expect(validRemovedOrdinals("")).toBe(true);
  expect(validRemovedOrdinals("1")).toBe(true);
  expect(validRemovedOrdinals("1,2,17")).toBe(true);
  expect(validRemovedOrdinals("\\d")).toBe(false);
  expect(validRemovedOrdinals("1,0x2")).toBe(false);
});

test("operator profile catalogue rejects unlisted production controls", () => {
  const raw = JSON.stringify([
    {
      profile_id: "AD763A0336D92204",
      client_name: "Paying Client",
      destination_name: "Client Jobs",
    },
    {
      profile_id: "ad763a0336d92204",
      client_name: "Duplicate",
      destination_name: "Ignored",
    },
    {
      profile_id: "not-a-profile",
      client_name: "Invalid",
      destination_name: "Ignored",
    },
  ]);
  expect(parseOperatorProfiles(raw)).toEqual([
    {
      profile_id: "ad763a0336d92204",
      client_name: "Paying Client",
      destination_name: "Client Jobs",
    },
  ]);
  expect(isOperatorProfileAllowed(raw, "ad763a0336d92204")).toBe(true);
  expect(isOperatorProfileAllowed(raw, "0123456789abcdef")).toBe(false);
  expect(isOperatorProfileAllowed(undefined, "0123456789abcdef")).toBe(false);
});

test("control API rejects unconfigured, invalid, and cross-origin mutations", async ({ request }) => {
  const unconfigured = await request.post("/api/control/dispatch", {
    headers: { Origin: "http://127.0.0.1:3000" },
    data: {
      command: "inventory-refresh",
      workday_targets: "1",
      workday_detail_concurrency: "4",
    },
  });
  expect(unconfigured.status()).toBe(503);

  const invalidYieldBudget = await request.post("/api/control/dispatch", {
    headers: { Origin: "http://127.0.0.1:3000" },
    data: {
      command: "inventory-refresh",
      workday_targets: "1",
      workday_detail_concurrency: "4",
      yield_extra_budget: "999",
    },
  });
  expect(invalidYieldBudget.status()).toBe(400);

  const invalidProfile = await request.post("/api/control/dispatch", {
    headers: { Origin: "http://127.0.0.1:3000" },
    data: {
      command: "client-control",
      operation: "pause",
      profile_id: "not-a-control-id",
    },
  });
  expect(invalidProfile.status()).toBe(400);

  const maliciousTimezone = await request.post("/api/control/dispatch", {
    headers: { Origin: "http://127.0.0.1:3000" },
    data: {
      command: "client-control",
      operation: "set-timezone",
      profile_id: "0123456789abcdef",
      timezone: "\"; echo pwned; #",
    },
  });
  expect(maliciousTimezone.status()).toBe(403);

  const maliciousBatch = await request.post("/api/control/dispatch", {
    headers: { Origin: "http://127.0.0.1:3000" },
    data: {
      command: "client-control",
      operation: "release-batch",
      profile_id: "0123456789abcdef",
      batch_id: "\"; echo pwned; #",
    },
  });
  expect(maliciousBatch.status()).toBe(403);

  const crossOrigin = await request.post("/api/control/dispatch", {
    headers: { Origin: "https://example.invalid" },
    data: {
      command: "inventory-refresh",
      workday_targets: "1",
      workday_detail_concurrency: "4",
    },
  });
  expect(crossOrigin.status()).toBe(403);
});

test("operator command center exposes pending review batch without opaque IDs", async ({ page }) => {
  await page.route("**/api/control/status", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        data: {
          control_ready: true,
          inventory: {
            name: "Inventory",
            state: "active",
            url: "https://example.invalid/inventory",
            runs: [],
          },
          delivery: {
            name: "Delivery",
            state: "active",
            url: "https://example.invalid/delivery",
            runs: [],
          },
          operator_snapshot: {
            complete: true,
            state_error: null,
            truncated: false,
            run: {
              id: 43,
              run_number: 43,
              status: "completed",
              conclusion: "success",
              created_at: "2026-10-06T18:59:46Z",
              updated_at: "2026-10-06T19:12:25Z",
              url: "https://example.invalid/run/43",
            },
            profiles: [
              {
                action: "awaiting_release",
                profile_id: "ad763a0336d92204",
                batch_id: "f96331fa-7c62-5793-b2e5-ea395286d416",
                batch_status: "prepared",
                requested_quota: 100,
                selected_count: 1,
                shortfall: 99,
                fresh_eligible_employers: 1,
                match_eligible_postings: 30,
                needs_review_postings: 0,
                selection_eligible_postings: 30,
                stale_posting_suppressed_groups: 29,
                company_cap_suppressed_groups: 0,
                pending_items: [
                  {
                    ordinal: 1,
                    title: "Software Engineer",
                    company: "Acme",
                    link: "https://example.invalid/job-1",
                    platform: "Greenhouse",
                  },
                ],
                pending_items_truncated: false,
                client_funnel: null,
              },
            ],
          },
        },
      }),
    });
  });

  const dispatched: Record<string, unknown>[] = [];
  await page.route("**/api/control/dispatch", async (route) => {
    dispatched.push(route.request().postDataJSON() as Record<string, unknown>);
    await route.fulfill({
      status: 202,
      contentType: "application/json",
      body: JSON.stringify({ data: { accepted: true } }),
    });
  });

  await page.goto("/operations");
  // Technical controls stay hidden during normal use; open them explicitly
  // for legacy backend-control regression coverage.
  await page.locator("#manual-controls > summary").click();

  await expect(page.getByRole("heading", { name: "Your next steps" })).toBeVisible();
  await expect(page.getByText("1 job is waiting for approval")).toBeVisible();
  await expect(page.getByText("Software Engineer", { exact: true })).toBeVisible();
  await expect(page.getByRole("link", { name: "Open job" })).toHaveAttribute(
    "href",
    "https://example.invalid/job-1",
  );
  await expect(page.getByRole("link", { name: "Open job" })).toHaveAttribute("target", "_blank");
  await expect(page.getByRole("link", { name: "Open job" })).toHaveAttribute("rel", /noopener/);
  await expect(
    page.locator(".operator-batch-card").getByText(
      "Example client — Example delivery destination",
      { exact: true },
    ),
  ).toBeVisible();

  const release = page.getByRole("button", { name: "Release 1 job" });
  await release.click();
  const confirmRelease = page.getByRole("dialog", { name: "Release jobs for Example client — Example delivery destination?" });
  await expect(confirmRelease).toBeVisible();
  expect(dispatched).toHaveLength(0);
  await confirmRelease.getByRole("button", { name: "Cancel" }).click();
  expect(dispatched).toHaveLength(0);
  await release.click();
  await expect(confirmRelease).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(confirmRelease).not.toBeVisible();
  expect(dispatched).toHaveLength(0);
  await expect(release).toBeFocused();
  await release.click();
  await confirmRelease.getByRole("button", { name: "Send to Sheet" }).click();
  await expect.poll(() => dispatched.length).toBe(1);
  await expect(release).toHaveCount(0); // Pending commands hide actions until state is verified.
  expect(dispatched[0]).toMatchObject({
    command: "client-control",
    operation: "release-batch",
    profile_id: "ad763a0336d92204",
    batch_id: "f96331fa-7c62-5793-b2e5-ea395286d416",
  });
});

test("pending batch actions fail closed when the client label is unavailable", async ({ page }) => {
  await page.route("**/api/control/status", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        data: {
          control_ready: true,
          inventory: { name: "Inventory", state: "active", url: "https://example.invalid/inventory", runs: [] },
          delivery: { name: "Delivery", state: "active", url: "https://example.invalid/delivery", runs: [] },
          operator_snapshot: {
            complete: true,
            state_error: null,
            truncated: false,
            run: {
              id: 44,
              run_number: 44,
              status: "completed",
              conclusion: "success",
              created_at: "2026-10-06T19:00:00Z",
              updated_at: "2026-10-06T19:10:00Z",
              url: "https://example.invalid/run/44",
            },
            profiles: [
              {
                action: "awaiting_release",
                profile_id: "0123456789abcdef",
                batch_id: "f96331fa-7c62-5793-b2e5-ea395286d416",
                batch_status: "prepared",
                requested_quota: 100,
                selected_count: 1,
                shortfall: 99,
                fresh_eligible_employers: 1,
                match_eligible_postings: 30,
                needs_review_postings: 0,
                selection_eligible_postings: 30,
                stale_posting_suppressed_groups: 29,
                company_cap_suppressed_groups: 0,
                pending_items: [
                  {
                    ordinal: 1,
                    title: "Software Engineer",
                    company: "Acme",
                    link: "https://example.invalid/job-1",
                    platform: "Greenhouse",
                  },
                ],
                pending_items_truncated: false,
                client_funnel: null,
              },
            ],
          },
        },
      }),
    });
  });
  await page.goto("/operations");
  // Technical controls stay hidden during normal use; open them explicitly
  // for legacy backend-control regression coverage.
  await page.locator("#manual-controls > summary").click();
  await expect(
    page.locator(".operator-batch-card").getByText("Client name unavailable", { exact: true }),
  ).toBeVisible();
  await expect(page.getByRole("button", { name: "Release 1 job" })).toBeDisabled();
  await expect(page.getByRole("button", { name: "Discard" })).toBeDisabled();
  await expect(page.getByText(/Batch actions are locked/)).toBeVisible();
});

test("journaled delivery recovery is visible and cannot be discarded", async ({ page }) => {
  await page.route("**/api/control/status", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        data: {
          control_ready: true,
          inventory: { name: "Inventory", state: "active", url: "https://example.invalid/inventory", runs: [] },
          delivery: { name: "Delivery", state: "active", url: "https://example.invalid/delivery", runs: [] },
          operator_snapshot: {
            complete: true,
            state_error: null,
            run: null,
            truncated: false,
            profiles: [
              {
                action: "reconciliation_required",
                profile_id: "ad763a0336d92204",
                profile_status: "active",
                delivery_mode: "review",
                daily_quota: 100,
                sheet_status: "ready",
                delivered_today: 0,
                batch_id: "f96331fa-7c62-5793-b2e5-ea395286d416",
                batch_status: "failed",
                requested_quota: 100,
                selected_count: 1,
                shortfall: 99,
                fresh_eligible_employers: 1,
                match_eligible_postings: 1,
                needs_review_postings: 0,
                selection_eligible_postings: 1,
                stale_posting_suppressed_groups: 0,
                company_cap_suppressed_groups: 0,
                pending_items: [],
                pending_items_truncated: false,
                recovery_required: true,
                client_funnel: null,
              },
            ],
          },
        },
      }),
    });
  });

  await page.goto("/operations");
  // Technical controls stay hidden during normal use; open them explicitly
  // for legacy backend-control regression coverage.
  await page.locator("#manual-controls > summary").click();
  await expect(page.getByText("A Sheet delivery needs safe recovery")).toBeVisible();
  await expect(page.getByRole("button", { name: "Retry safe delivery" })).toBeEnabled();
  await expect(page.getByRole("button", { name: "Discard" })).toBeDisabled();
  await expect(page.getByText(/Discard is locked because this batch has a delivery journal/)).toBeVisible();
});

test("unverified latest operator state locks state-dependent controls", async ({ page }) => {
  const dispatched: Record<string, unknown>[] = [];
  await page.route("**/api/control/dispatch", async (route) => {
    dispatched.push(route.request().postDataJSON() as Record<string, unknown>);
    await route.fulfill({
      status: 202,
      contentType: "application/json",
      body: JSON.stringify({
        data: {
          accepted: true,
          control_request_id: route.request().postDataJSON().control_request_id,
        },
      }),
    });
  });

  await page.route("**/api/control/status", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        data: {
          control_ready: true,
          inventory: {
            name: "Inventory",
            state: "active",
            url: "https://example.invalid/inventory",
            runs: [],
          },
          delivery: {
            name: "Delivery",
            state: "active",
            url: "https://example.invalid/delivery",
            runs: [],
          },
          operator_snapshot: {
            complete: false,
            state_error:
              "Latest JobSift mutation completed, but its authoritative state snapshot is unavailable.",
            run: {
              id: 45,
              run_number: 45,
              status: "completed",
              conclusion: "failure",
              created_at: "2026-10-06T20:00:00Z",
              updated_at: "2026-10-06T20:05:00Z",
              url: "https://example.invalid/run/45",
              kind: "delivery",
            },
            truncated: false,
            profiles: [],
          },
        },
      }),
    });
  });

  await page.goto("/operations");
  // Technical controls stay hidden during normal use; open them explicitly
  // for legacy backend-control regression coverage.
  await page.locator("#manual-controls > summary").click();
  await expect(
    page.locator(".operator-command-center").getByRole("alert"),
  ).toContainText("Client state could not be verified");
  await expect(page.getByText(/No review batch is blocking/)).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Run inventory refresh" })).toBeDisabled();
  await expect(page.getByRole("button", { name: "Check Sheet", exact: true }).last()).toBeDisabled();
  await expect(page.getByLabel("What do you want to do?")).toBeDisabled();

  await page.getByText("Advanced recovery (may use Neon)", { exact: true }).click();
  const sync = page.getByRole("button", { name: "Request client snapshot" });
  await expect(sync).toBeEnabled();
  await sync.click();
  await expect.poll(() => dispatched.length).toBe(1);
  expect(dispatched[0]).toMatchObject({
    command: "client-control",
    operation: "list",
  });
});

test("failed status refresh locks actions from the previous verified snapshot", async ({ page }) => {
  let failStatus = false;
  await page.route("**/api/control/status", async (route) => {
    if (failStatus) {
      await route.fulfill({
        status: 503,
        contentType: "application/json",
        body: JSON.stringify({
          error: { message: "Could not load JobSift workflow status." },
        }),
      });
      return;
    }
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        data: {
          control_ready: true,
          inventory: {
            name: "Inventory",
            state: "active",
            url: "https://example.invalid/inventory",
            runs: [],
          },
          delivery: {
            name: "Delivery",
            state: "active",
            url: "https://example.invalid/delivery",
            runs: [],
          },
          operator_snapshot: {
            complete: true,
            state_error: null,
            run: null,
            truncated: false,
            profiles: [
              {
                action: "awaiting_release",
                profile_id: "ad763a0336d92204",
                profile_status: "active",
                delivery_mode: "review",
                daily_quota: 100,
                sheet_status: "ready",
                delivered_today: 0,
                batch_id: "f96331fa-7c62-5793-b2e5-ea395286d416",
                batch_status: "prepared",
                requested_quota: 100,
                selected_count: 1,
                shortfall: 99,
                fresh_eligible_employers: 1,
                match_eligible_postings: 1,
                needs_review_postings: 0,
                selection_eligible_postings: 1,
                stale_posting_suppressed_groups: 0,
                company_cap_suppressed_groups: 0,
                pending_items: [],
                pending_items_truncated: false,
                recovery_required: false,
                client_funnel: null,
              },
            ],
          },
        },
      }),
    });
  });

  await page.goto("/operations");
  // Technical controls stay hidden during normal use; open them explicitly
  // for legacy backend-control regression coverage.
  await page.locator("#manual-controls > summary").click();
  const release = page.getByRole("button", { name: "Release 1 job" });
  await expect(release).toBeEnabled();

  failStatus = true;
  await page.locator(".operator-driving-home").getByRole("button", { name: /^(Refresh status|Check status|Check again)$/ }).click();
  await expect(page.getByText("Could not load JobSift workflow status.")).toBeVisible();
  await expect(release).toHaveCount(0); // A failed refresh removes actions based on stale evidence.
});

test("a newer authoritative snapshot can prove a dispatched command was superseded", async ({ page }) => {
  let requestedId = "";
  const newerId = "22222222-2222-4222-8222-222222222222";
  let commandAccepted = false;

  await page.route("**/api/control/status*", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        data: {
          control_ready: true,
          inventory: {
            name: "Inventory",
            state: "active",
            url: "https://example.invalid/inventory",
            runs: [],
          },
          delivery: {
            name: "Delivery",
            state: "active",
            url: "https://example.invalid/delivery",
            runs: [],
          },
          operator_snapshot: {
            complete: true,
            observed_at: commandAccepted
              ? "2026-10-06T20:10:00Z"
              : "2026-10-06T20:00:00Z",
            control_request_id: commandAccepted ? newerId : null,
            confirmed_control_request_id: commandAccepted ? requestedId : null,
            confirmed_run: commandAccepted ? {
              status: "completed", conclusion: "success",
              run_number: 1, url: "https://github.com/NicoCipher/JobSift/actions/runs/1",
            } : null,
            state_error: null,
            run: {
              id: commandAccepted ? 2 : 1,
              run_number: commandAccepted ? 2 : 1,
              status: "completed",
              conclusion: "success",
              created_at: "2026-10-06T20:00:00Z",
              updated_at: commandAccepted
                ? "2026-10-06T20:10:00Z"
                : "2026-10-06T20:00:00Z",
              url: "https://example.invalid/state",
              kind: "inventory",
            },
            truncated: false,
            profiles: [],
          },
        },
      }),
    });
  });

  await page.route("**/api/control/dispatch", async (route) => {
    commandAccepted = true;
    requestedId = route.request().postDataJSON().control_request_id;
    await route.fulfill({
      status: 202,
      contentType: "application/json",
      body: JSON.stringify({
        data: {
          accepted: true,
          control_request_id: requestedId,
        },
      }),
    });
  });

  await page.goto("/operations");
  // Technical controls stay hidden during normal use; open them explicitly
  // for legacy backend-control regression coverage.
  await page.locator("#manual-controls > summary").click();
  const runNow = page.getByRole("button", { name: "Run inventory refresh" });
  await expect(runNow).toBeEnabled();
  await runNow.click();
  await expect(runNow).toBeDisabled();

  await page.locator(".operator-driving-home").getByRole("button", { name: /^(Refresh status|Check status|Check again)$/ }).click();
  await expect(runNow).toBeEnabled();
});

test("truncated operator state never claims all clients are clear", async ({ page }) => {
  await page.route("**/api/control/status", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        data: {
          control_ready: true,
          inventory: { name: "Inventory", state: "active", url: "https://example.invalid/inventory", runs: [] },
          delivery: { name: "Delivery", state: "active", url: "https://example.invalid/delivery", runs: [] },
          operator_snapshot: {
            run: null,
            truncated: true,
            profiles: [
              {
                action: "ready",
                profile_id: "ad763a0336d92204",
                profile_status: "active",
                delivery_mode: "review",
                daily_quota: 100,
                sheet_status: "ready",
                delivered_today: 0,
                batch_id: null,
                batch_status: null,
                requested_quota: null,
                selected_count: null,
                shortfall: null,
                fresh_eligible_employers: null,
                match_eligible_postings: null,
                needs_review_postings: null,
                selection_eligible_postings: null,
                stale_posting_suppressed_groups: null,
                company_cap_suppressed_groups: null,
                pending_items: [],
                pending_items_truncated: false,
                recovery_required: false,
                client_funnel: null,
              },
            ],
          },
        },
      }),
    });
  });

  await page.goto("/operations");
  // Technical controls stay hidden during normal use; open them explicitly
  // for legacy backend-control regression coverage.
  await page.locator("#manual-controls > summary").click();
  await expect(page.getByText(/Client state is incomplete/)).toBeVisible();
  await expect(page.getByText(/No review batch is blocking/)).toHaveCount(0);
});

test("yield-aware scheduling is visible and dispatches guarded bonus capacity", async ({ page }) => {
  await page.route("**/api/control/status", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        data: {
          control_ready: true,
          inventory: {
            name: "Inventory",
            state: "active",
            url: "https://example.invalid/inventory",
            runs: [],
          },
          delivery: {
            name: "Delivery",
            state: "active",
            url: "https://example.invalid/delivery",
            runs: [],
          },
          operator_snapshot: {
            complete: true,
            observed_at: "2026-10-09T12:00:00Z",
            state_error: null,
            truncated: false,
            run: null,
            profiles: [],
          },
        },
      }),
    });
  });

  const dispatched: Record<string, unknown>[] = [];
  await page.route("**/api/control/dispatch", async (route) => {
    dispatched.push(route.request().postDataJSON() as Record<string, unknown>);
    await route.fulfill({
      status: 202,
      contentType: "application/json",
      body: JSON.stringify({ data: { accepted: true } }),
    });
  });

  await page.goto("/operations");
  // Technical controls stay hidden during normal use; open them explicitly
  // for legacy backend-control regression coverage.
  await page.locator("#manual-controls > summary").click();
  const statusSection = page
    .locator("section")
    .filter({ has: page.getByRole("heading", { name: "System Status" }) });
  await expect(statusSection.getByText("Yield-aware scheduling", { exact: true })).toBeVisible();
  await expect(statusSection.getByText(/72-hour evidence window/)).toBeVisible();
  await expect(statusSection.getByText(/100 bonus targets/)).toBeVisible();

  const searchOptionsSection = page
    .locator("section")
    .filter({ has: page.getByRole("heading", { name: "Search options" }) });
  await searchOptionsSection.getByText("Advanced sourcing controls", { exact: true }).click();
  await searchOptionsSection
    .getByRole("combobox", { name: "Yield-aware bonus targets" })
    .selectOption("50");
  await searchOptionsSection.getByRole("button", { name: "Run custom sourcing" }).click();

  await expect.poll(() => dispatched.length).toBe(1);
  expect(dispatched[0]).toMatchObject({
    command: "inventory-refresh",
    workday_targets: "1",
    workday_detail_concurrency: "4",
    yield_extra_budget: "50",
  });
});

test("client Sheet controls keep listed and manual targets explicit", async ({ page }) => {
  let stateVersion = 0;
  let lastControlRequestId: string | null = null;
  await page.route("**/api/control/status*", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        data: {
          control_ready: true,
          inventory: { name: "Inventory", state: "active", url: "https://example.invalid/inventory", runs: [] },
          delivery: { name: "Delivery", state: "active", url: "https://example.invalid/delivery", runs: [] },
          operator_snapshot: {
            complete: true,
            observed_at: `2026-10-06T20:00:0${stateVersion}Z`,
            control_request_id: lastControlRequestId,
            confirmed_control_request_id: lastControlRequestId,
            state_error: null,
            run: {
              id: 100 + stateVersion,
              run_number: 100 + stateVersion,
              status: "completed",
              conclusion: "success", // deliberately newer, unrelated run
              created_at: "2026-10-06T20:00:00Z",
              updated_at: `2026-10-06T20:00:0${stateVersion}Z`,
              url: "https://example.invalid/state",
              kind: "delivery",
            },
            confirmed_run: lastControlRequestId
              ? {
                  status: "completed",
                  conclusion: stateVersion === 1 ? "failure" : "success",
                  run_number: 90 + stateVersion,
                  url: "https://github.com/NicoCipher/JobSift/actions/runs/900001",
                }
              : null,
            truncated: false,
            profiles: [],
          },
        },
      }),
    });
  });

  const dispatched: Record<string, unknown>[] = [];
  await page.route("**/api/control/dispatch", async (route) => {
    dispatched.push(route.request().postDataJSON() as Record<string, unknown>);
    stateVersion += 1;
    lastControlRequestId = route.request().postDataJSON().control_request_id;
    await route.fulfill({
      status: 202,
      contentType: "application/json",
      body: JSON.stringify({
        data: {
          accepted: true,
          control_request_id: lastControlRequestId,
        },
      }),
    });
  });

  await page.goto("/operations");
  // Technical controls stay hidden during normal use; open them explicitly
  // for legacy backend-control regression coverage.
  await page.locator("#manual-controls > summary").click();
  const deliveryProfile = page.getByRole("combobox", { name: "Delivery profile", exact: true });
  const clientSheet = page.getByRole("combobox", { name: "Client Sheet", exact: true });
  await expect(deliveryProfile).toHaveValue("ad763a0336d92204");
  await expect(clientSheet).toHaveValue("ad763a0336d92204");
  await expect(deliveryProfile.locator("option").first()).toHaveText(
    "Example client — Example delivery destination",
  );

  await page.getByRole("combobox", { name: "What do you want to do?" }).selectOption("pause");
  await page.getByRole("button", { name: "Pause delivery" }).click();
  const confirmPause = page.getByRole("dialog", { name: "Confirm delivery action" });
  await expect(confirmPause).toBeVisible();
  await expect(confirmPause).toContainText("Example client — Example delivery destination");
  await confirmPause.getByRole("button", { name: "Pause delivery" }).click();
  await expect.poll(() => dispatched.length).toBe(1);
  // Latest unrelated run is green; the correlated requested delivery failed.
  await expect(page.locator(".operator-feedback-stack .operator-notice[data-tone=error]")).toContainText("failed operation");
  const hero = page.locator(".operator-driving-home");
  await expect(hero.getByRole("heading", { name: "Your requested operation failed" })).toBeVisible();
  await expect(hero.getByRole("link", { name: "View failed operation" })).toHaveAttribute("href", "https://github.com/NicoCipher/JobSift/actions/runs/900001");
  // The warning survives a full remount; the newer unrelated green run must not erase it.
  await page.reload();
  await expect(page.locator(".operator-driving-home").getByRole("heading", { name: "Your requested operation failed" })).toBeVisible();
  await expect(page.locator(".operator-driving-home").getByRole("link", { name: "View failed operation" })).toHaveAttribute("href", "https://github.com/NicoCipher/JobSift/actions/runs/900001");
  await expect(hero.getByRole("heading", { name: "No approval is needed right now" })).toHaveCount(0);
  expect(dispatched[0]?.profile_id).toBe("ad763a0336d92204");
  expect(JSON.stringify(dispatched[0])).not.toContain("example-client");
  expect(JSON.stringify(dispatched[0])).not.toContain("example-destination");
  await page.locator(".operator-driving-home").getByRole("button", { name: /^(Refresh status|Check status|Check again)$/ }).click();

  await page.locator("#manual-controls > summary").click();
  const sheetBlock = page
    .locator(".operations-client-block")
    .filter({ has: page.getByRole("heading", { name: "Google Sheet" }) });
  await sheetBlock.getByText("Advanced target", { exact: true }).click();
  const sheetTarget = sheetBlock.getByRole("combobox", { name: "Target by" });
  await expect(sheetTarget).toBeEnabled();
  await sheetTarget.selectOption("manual");
  await sheetBlock.getByRole("textbox", { name: "Profile ID" }).fill("0123456789abcdef");
  await sheetBlock.getByRole("button", { name: "Check Sheet" }).click();
  await expect.poll(() => dispatched.length).toBe(2);
  await expect(page.locator(".operator-feedback-stack .operator-notice[data-tone=success]")).toContainText("successful operation");
  await expect(page.locator(".operator-driving-home").getByRole("heading", { name: "Your requested operation failed" })).toHaveCount(0);
  await page.reload();
  await expect(page.locator(".operator-driving-home").getByRole("heading", { name: "Your requested operation failed" })).toHaveCount(0);
  await expect.poll(() => page.evaluate(() => localStorage.getItem("jobsift:unresolved-failed-operation:v1"))).toBeNull();
  expect(dispatched[1]?.profile_id).toBe("0123456789abcdef");
  await page.locator("#manual-controls > summary").click();
  await sheetBlock.getByText("Advanced target", { exact: true }).click();
  await page.locator(".operator-driving-home").getByRole("button", { name: /^(Refresh status|Check status|Check again)$/ }).click();
  await expect(sheetTarget).toBeEnabled();

  await sheetTarget.selectOption("listed");
  await expect(sheetBlock.getByRole("textbox", { name: "Profile ID" })).toHaveCount(0);
  await sheetBlock.getByRole("button", { name: "Check Sheet" }).click();
  await expect.poll(() => dispatched.length).toBe(3);
  expect(dispatched[2]?.profile_id).toBe("ad763a0336d92204");
  await page.locator(".operator-driving-home").getByRole("button", { name: /^(Refresh status|Check status|Check again)$/ }).click();

  const deliveryBlock = page
    .locator(".operations-client-block")
    .filter({ has: page.getByRole("heading", { name: "Delivery" }) });
  await deliveryBlock.getByText("Advanced target", { exact: true }).click();
  const deliveryTarget = deliveryBlock.getByRole("combobox", { name: "Target client by" });
  await expect(deliveryTarget).toBeEnabled();
  await deliveryTarget.selectOption("manual");
  await deliveryBlock.getByRole("textbox", { name: "Profile ID" }).fill("fedcba9876543210");
  await deliveryBlock.getByRole("combobox", { name: "What do you want to do?" }).selectOption("set-quota");
  await deliveryBlock.getByRole("button", { name: "Save daily limit" }).click();
  await expect.poll(() => dispatched.length).toBe(4);
  expect(dispatched[3]?.profile_id).toBe("fedcba9876543210");
  await page.locator(".operator-driving-home").getByRole("button", { name: /^(Refresh status|Check status|Check again)$/ }).click();
  await expect(deliveryTarget).toBeEnabled();

  await deliveryTarget.selectOption("listed");
  await expect(deliveryBlock.getByRole("textbox", { name: "Profile ID" })).toHaveCount(0);
  await deliveryBlock.getByRole("button", { name: "Save daily limit" }).click();
  await expect.poll(() => dispatched.length).toBe(5);
  expect(dispatched[4]?.profile_id).toBe("ad763a0336d92204");
});

test("partial run is data, not a service failure; missing and zero are explicit", async ({
  page,
}) => {
  await page.goto("/runs");
  await expect(
    page.getByRole("heading", {
      name: "Partial — retained results with a source failure",
    }),
  ).toBeVisible();
  await expect(page.getByText("Workday · network_failure")).toBeVisible();
  await expect(
    page.getByRole("row").filter({ hasText: "CSV rows appended" }),
  ).toContainText("0");
  await expect(
    page.getByRole("row").filter({ hasText: "Normalized" }),
  ).toContainText("Not reported");
});
test("baseline fixture preserves 62 postings and 56 equivalent groups", async ({
  page,
}) => {
  await page.goto("/diagnostics");
  await expect(
    page.getByRole("row").filter({ hasText: "Eligible postings" }),
  ).toContainText("62");
  await expect(
    page.getByRole("row").filter({ hasText: "Equivalent fresh groups" }),
  ).toContainText("56");
  await expect(
    page.getByRole("heading", { name: /Frozen V2 equivalent baseline/ }),
  ).toBeVisible();
  await expect(page.getByText("62 fresh groups", { exact: false })).toHaveCount(
    0,
  );
});
test("all routes render one main heading and no browser errors", async ({
  page,
}) => {
  const errors: string[] = [];
  page.on("pageerror", (e) => errors.push(e.message));
  for (const route of [
    "/dashboard",
    "/operations",
    "/jobs",
    "/review",
    "/briefs",
    "/runs",
    "/history",
    "/diagnostics",
    "/settings",
  ]) {
    await page.goto(route);
    await expect(
      page.getByRole("main").getByRole("heading", { level: 1 }),
    ).toHaveCount(1);
    await expect(
      page.getByText("Development fixtures", { exact: true }),
    ).toBeVisible();
  }
  expect(errors).toEqual([]);
});
for (const width of [320, 768, 1024, 1440])
  test(`responsive ${width}px and readable detail`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 });
    await page.goto("/jobs");
    await expect(page.locator(".jobs-table tbody tr")).toHaveCount(40);
    expect(
      await page.evaluate(
        () => document.documentElement.scrollWidth <= innerWidth,
      ),
    ).toBe(true);
    if (width < 1024) {
      await expect(
        page.getByRole("button", { name: "Menu", exact: true }),
      ).toBeVisible();
      await page.getByRole("button", { name: "Menu", exact: true }).click();
      await expect(page.getByRole("dialog")).toBeVisible();
      await page.keyboard.press("Escape");
      await expect(
        page.getByRole("button", { name: "Menu", exact: true }),
      ).toBeFocused();
    } else {
      await expect(
        page.getByRole("columnheader", { name: "Role", exact: true }),
      ).toBeVisible();
      await expect(
        page.getByRole("columnheader", { name: "Company", exact: true }),
      ).toBeVisible();
    }
    const link = page
      .locator(
        width < 1024 ? ".mobile-jobs .job-link" : ".jobs-table .job-link",
      )
      .first();
    await link.click();
    await expect(page.locator("#detail-title")).toBeFocused();
    expect(
      await page.evaluate(
        () => document.documentElement.scrollWidth <= innerWidth,
      ),
    ).toBe(true);
    await page.getByRole("button", { name: "Close detail" }).click();
    await expect(link).toBeFocused();
  });
test("1440×900 meets default density; theme and shortcut preferences persist", async ({
  page,
}) => {
  await page.goto("/jobs");
  await expect(page.locator(".jobs-table tbody tr")).toHaveCount(40);
  const measurement = await page
    .locator(".jobs-table tbody tr")
    .evaluateAll((rows) => ({
      visible: rows.filter(
        (r) =>
          r.getBoundingClientRect().top >= 0 &&
          r.getBoundingClientRect().bottom <= innerHeight,
      ).length,
      height: rows[0].getBoundingClientRect().height,
    }));
  console.log("1440x900 default density", measurement);
  expect(measurement.visible).toBeGreaterThanOrEqual(16);
  expect(measurement.height).toBeGreaterThanOrEqual(40);
  await page.goto("/settings");
  await page
    .getByRole("combobox", { name: "Theme", exact: true })
    .selectOption("dark");
  await expect(page.locator("html")).toHaveAttribute("data-theme", "dark");
  await expect.poll(() => page.evaluate(() => {
    const value = localStorage.getItem("jobsift-presentation");
    return value ? JSON.parse(value).theme : null;
  })).toBe("dark");
  await page.reload();
  await expect(page.locator("html")).toHaveAttribute("data-theme", "dark");
  await page
    .getByRole("combobox", {
      name: "Character keyboard shortcuts",
      exact: true,
    })
    .selectOption("disabled");
  await page.goto("/jobs");
  await page.locator(".jobs-table .job-link").first().focus();
  await page.keyboard.press("/");
  await expect(page.getByRole("searchbox")).not.toBeFocused();
});

test("browser Back preserves the second cursor page and snapshot", async ({
  page,
}) => {
  await page.goto("/jobs");
  await page.getByRole("button", { name: "Next", exact: true }).click();
  const rows = page.locator(".jobs-table .job-link");
  await expect(rows).toHaveCount(4);
  const title = await rows.first().textContent();
  await rows.first().click();
  await expect(page.locator("#detail-title")).toBeFocused();
  await page.goBack();
  await expect(page.locator(".detail")).toHaveCount(0);
  await expect(rows).toHaveCount(4);
  await expect(rows.first()).toHaveText(title!);
});

test("mobile filter dialog restores focus after Escape", async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 900 });
  await page.goto("/jobs");
  const trigger = page.getByRole("button", { name: "Filters", exact: true });
  await trigger.click();
  await expect(page.getByRole("dialog", { name: "Job filters" })).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(page.getByRole("dialog")).toHaveCount(0);
  await expect(trigger).toBeFocused();
});

test("slash preserves native editing for all contenteditable forms", async ({ page }) => {
  await page.goto("/jobs");
  await expect(page.locator(".jobs-table tbody tr")).toHaveCount(40);
  for (const value of ["", "plaintext-only", "true"]) {
    await page.evaluate((attribute) => {
      document.querySelector("#review-editor")?.remove();
      const editor = document.createElement("div");
      editor.id = "review-editor";
      editor.setAttribute("contenteditable", attribute);
      document.querySelector("main")!.prepend(editor);
      editor.focus();
    }, value);
    await page.keyboard.type("/");
    await expect.soft(page.locator("#review-editor")).toBeFocused();
    await expect.soft(page.locator("#review-editor")).toHaveText("/");
  }
});

test("200 percent text keeps match status inside its table cell", async ({ page }) => {
  await page.goto("/jobs");
  await expect(page.locator(".jobs-table tbody tr")).toHaveCount(40);
  await page.evaluate(() => { document.documentElement.style.fontSize = "32px"; });
  const geometry = await page.locator(".jobs-table tbody tr").first().evaluate((row) => ({
    statusRight: row.querySelector(".status")!.getBoundingClientRect().right,
    cellRight: row.querySelector(".match-col")!.getBoundingClientRect().right,
  }));
  expect(geometry.statusRight).toBeLessThanOrEqual(geometry.cellRight);
});

test("copied and new-tab detail links preserve snapshot identity and recover explicitly", async ({ page, context }) => {
  await page.goto("/jobs");
  const row = page.locator(".jobs-table .job-link").first();
  await expect(row).toBeVisible();
  const href = (await row.getAttribute("href"))!;
  const copied = new URL(href, page.url());
  const snapshot = copied.searchParams.get("snapshot_id");
  expect(snapshot).toBeTruthy();
  await row.click();
  await expect(page.locator(".detail")).toBeVisible();
  expect(new URL(page.url()).searchParams.get("snapshot_id")).toBe(snapshot);
  const tab = await context.newPage();
  await tab.goto(copied.toString());
  // Fixture snapshots are session-local: a new tab must not replace missing evidence silently.
  await expect(tab.locator("main [role=alert]")).toContainText("snapshot has expired");
  expect(new URL(tab.url()).searchParams.get("snapshot_id")).toBe(snapshot);
  await expect(tab.locator(".detail")).toHaveCount(0);
  await tab.getByRole("button", { name: "Refresh Jobs" }).click();
  await expect(tab.locator(".jobs-table tbody tr")).toHaveCount(40);
  await tab.close();
  copied.searchParams.delete("snapshot_id");
  await page.goto(copied.toString());
  await expect(page.locator("main [role=alert]")).toContainText("Snapshot unavailable");
  await expect(page.locator(".detail")).toHaveCount(0);
  await expect(page.locator(".jobs-table tbody tr")).toHaveCount(0);
  await page.getByRole("button", { name: "Refresh Jobs" }).click();
  await expect(page.locator(".jobs-table tbody tr")).toHaveCount(40);
});

test("nested editable descendants keep slash, j/k and detail Escape native", async ({ page }) => {
  await page.goto("/jobs");
  await page.locator(".jobs-table .job-link").first().click();
  await expect(page.locator("#detail-title")).toBeFocused();
  await page.evaluate(() => {
    const container = document.createElement("div");
    container.id = "nested-container";
    container.contentEditable = "true";
    const child = document.createElement("span");
    child.id = "nested-editor";
    child.textContent = "Seed";
    container.append(child);
    document.querySelector(".detail")!.append(container);
    container.focus();
    const range = document.createRange();
    range.selectNodeContents(child);
    range.collapse(false);
    window.getSelection()!.removeAllRanges();
    window.getSelection()!.addRange(range);
  });
  const prevented = await page.locator("#nested-editor").evaluate((child) =>
    ["/", "j", "k"].map((key) => {
      const event = new KeyboardEvent("keydown", { key, bubbles: true, cancelable: true });
      child.dispatchEvent(event);
      return event.defaultPrevented;
    })
  );
  expect(prevented).toEqual([false, false, false]);
  await page.keyboard.type("/jk");
  await expect(page.locator("#nested-container")).toBeFocused();
  await expect(page.locator("#nested-editor")).toHaveText("Seed/jk");
  await page.keyboard.press("Escape");
  await expect(page.locator(".detail")).toBeVisible();
  await page.locator("#detail-title").focus();
  await page.keyboard.press("Escape");
  await expect(page.locator(".detail")).toHaveCount(0);
  await page.keyboard.press("/");
  await expect(page.getByRole("searchbox")).toBeFocused();
});


test("Clients page shows operator state without exposing opaque identifiers", async ({ page }) => {
  await page.route("**/api/control/status*", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        data: {
          control_ready: true,
          inventory: { state: "active" },
          operator_snapshot: {
            complete: true,
            observed_at: "2026-10-07T05:30:00Z",
            confirmed_control_request_id: null,
            state_error: null,
            run: null,
            truncated: false,
            profiles: [
              {
                action: "awaiting_release",
                profile_id: "ad763a0336d92204",
                profile_status: "active",
                delivery_mode: "review",
                daily_quota: 100,
                sheet_status: "ready",
                delivered_today: 17,
                batch_id: "f96331fa-7c62-5793-b2e5-ea395286d416",
                batch_status: "prepared",
                requested_quota: 83,
                selected_count: 2,
                shortfall: 81,
                pending_items: [],
                pending_items_truncated: false,
                recovery_required: false,
                client_funnel: {
                  overall: {
                    confirmed_matches_0_24h: 63,
                  },
                  age_buckets: {},
                  delivery: {},
                },
              },
            ],
          },
        },
      }),
    });
  });

  await page.goto("/clients");
  await expect(page.getByRole("heading", { name: "Sheets", level: 1 })).toBeVisible();
  await expect(page.getByRole("heading", { name: "Example client" })).toBeVisible();
  await expect(page.getByText("Active", { exact: true })).toBeVisible();
  await page.locator(".client-card").getByText("Delivery details", { exact: true }).click();
  await expect(page.locator(".client-card-details").getByText("Review first", { exact: true })).toBeVisible();
  await expect(page.getByText("17", { exact: true })).toBeVisible();
  await expect(page.getByText("Sheet ready", { exact: true })).toBeVisible();
  await expect(page.getByText("63 jobs", { exact: true })).toBeVisible();
  await expect(page.getByRole("link", { name: "Review 2 jobs" })).toBeVisible();
  await expect(page.getByText("ad763a0336d92204")).toHaveCount(0);
  await expect(page.getByText("f96331fa-7c62-5793-b2e5-ea395286d416")).toHaveCount(0);
});

test("Review shows authoritative evidence and sends only kept jobs", async ({ page }) => {
  const batchId = "f96331fa-7c62-5793-b2e5-ea395286d416";
  const controlRequestId = "11111111-1111-4111-8111-111111111111";
  await page.route("**/api/control/status*", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        data: {
          control_ready: true,
          inventory: { state: "active" },
          operator_snapshot: {
            complete: true,
            observed_at: "2026-10-07T05:30:00Z",
            confirmed_control_request_id: null,
            state_error: null,
            run: null,
            truncated: false,
            profiles: [
              {
                action: "awaiting_release",
                profile_id: "ad763a0336d92204",
                profile_status: "active",
                delivery_mode: "review",
                daily_quota: 100,
                sheet_status: "ready",
                delivered_today: 17,
                batch_id: batchId,
                batch_status: "prepared",
                requested_quota: 83,
                selected_count: 2,
                shortfall: 81,
                pending_items: [],
                pending_items_truncated: false,
                recovery_required: false,
                client_funnel: null,
              },
            ],
          },
        },
      }),
    });
  });

  await page.route("**/api/control/review**", async (route) => {
    if (route.request().method() === "POST") {
      await route.fulfill({
        status: 202,
        contentType: "application/json",
        body: JSON.stringify({
          data: { state: "queued", control_request_id: controlRequestId },
        }),
      });
      return;
    }
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        data: {
          state: "ready",
          review: {
            observed_at: "2026-10-07T05:30:00Z",
            profile_id: "ad763a0336d92204",
            batch_id: batchId,
            generation_id: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
            batch_status: "prepared",
            selected_count: 2,
            requested_quota: 83,
            freshness_limit_hours: 24,
            safe_to_release: true,
            recovery_required: false,
            error: null,
            items: [
              {
                ordinal: 1,
                title: "Software Engineer",
                company: "Acme",
                application_link: "https://example.invalid/job-1",
                source: "Greenhouse",
                posted_at: "2026-10-07T02:30:00Z",
                age_hours: 3,
                location: "United States",
                remote_status: "remote",
                decision: "strong_match",
                matched_reasons: ["role title matched", "remote policy satisfied"],
                review_reasons: [],
                evidence_verified: true,
                release_ready: true,
                warnings: [],
              },
              {
                ordinal: 2,
                title: "Backend Developer",
                company: "Beta",
                application_link: "https://example.invalid/job-2",
                source: "Ashby",
                posted_at: "2026-10-07T01:30:00Z",
                age_hours: 4,
                location: "United States",
                remote_status: "remote",
                decision: "possible_match",
                matched_reasons: ["software role matched"],
                review_reasons: [],
                evidence_verified: true,
                release_ready: true,
                warnings: [],
              },
            ],
          },
        },
      }),
    });
  });

  const dispatched: Record<string, unknown>[] = [];
  await page.route("**/api/control/dispatch", async (route) => {
    dispatched.push(route.request().postDataJSON() as Record<string, unknown>);
    await route.fulfill({
      status: 202,
      contentType: "application/json",
      body: JSON.stringify({
        data: {
          accepted: true,
          control_request_id: route.request().postDataJSON().control_request_id,
        },
      }),
    });
  });

  await page.goto("/review");
  await page.getByRole("button", { name: "Load jobs to review" }).click();

  await expect(page.getByRole("heading", { name: "Software Engineer" })).toBeVisible();
  await expect(page.getByText("3h old", { exact: true })).toBeVisible();
  await expect(page.getByText("Greenhouse", { exact: true })).toBeVisible();
  await expect(page.getByText("Role title matched", { exact: true })).toBeVisible();
  await expect(page.getByRole("link", { name: "Open job" }).first()).toHaveAttribute(
    "href",
    "https://example.invalid/job-1",
  );

  const firstJob = page.locator(".review-job").first();
  await firstJob.getByRole("button", { name: "Remove" }).click();
  await expect(firstJob.getByText("Will not be sent")).toBeVisible();

  const send = page.getByRole("button", {
    name: "Send 1 job to Example client's Sheet",
  });
  await expect(send).toBeEnabled();
  await send.click();
  const confirmation = page.getByRole("dialog", { name: "Send approved jobs?" });
  await expect(confirmation).toBeVisible();
  expect(dispatched).toHaveLength(0);
  await confirmation.getByRole("button", { name: "Send 1 job" }).click();

  await expect.poll(() => dispatched.length).toBe(1);
  expect(dispatched[0]).toMatchObject({
    command: "client-control",
    operation: "release-selection",
    profile_id: "ad763a0336d92204",
    batch_id: batchId,
    removed_ordinals: "1",
    expected_generation_id: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
  });
  await expect(page.getByText("ad763a0336d92204")).toHaveCount(0);
  await expect(page.getByText(batchId)).toHaveCount(0);
});

test("Review locks unsafe kept evidence until the operator removes it", async ({ page }) => {
  const batchId = "f96331fa-7c62-5793-b2e5-ea395286d416";
  await page.route("**/api/control/status*", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        data: {
          control_ready: true,
          inventory: { state: "active" },
          operator_snapshot: {
            complete: true,
            observed_at: "2026-10-07T05:30:00Z",
            confirmed_control_request_id: null,
            state_error: null,
            run: null,
            truncated: false,
            profiles: [{
              action: "awaiting_release",
              profile_id: "ad763a0336d92204",
              profile_status: "active",
              delivery_mode: "review",
              daily_quota: 100,
              sheet_status: "ready",
              delivered_today: 0,
              batch_id: batchId,
              batch_status: "prepared",
              requested_quota: 2,
              selected_count: 2,
              shortfall: 0,
              pending_items: [],
              pending_items_truncated: false,
              recovery_required: false,
              client_funnel: null,
            }],
          },
        },
      }),
    });
  });
  await page.route("**/api/control/review**", async (route) => {
    if (route.request().method() === "POST") {
      await route.fulfill({
        status: 202,
        contentType: "application/json",
        body: JSON.stringify({
          data: {
            state: "queued",
            control_request_id: "11111111-1111-4111-8111-111111111111",
          },
        }),
      });
      return;
    }
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        data: {
          state: "ready",
          review: {
            observed_at: "2026-10-07T05:30:00Z",
            profile_id: "ad763a0336d92204",
            batch_id: batchId,
            generation_id: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
            batch_status: "prepared",
            selected_count: 2,
            requested_quota: 2,
            freshness_limit_hours: 24,
            safe_to_release: false,
            recovery_required: false,
            error: null,
            items: [
              {
                ordinal: 1,
                title: "Safe role",
                company: "Acme",
                application_link: "https://example.invalid/safe",
                source: "Greenhouse",
                posted_at: "2026-10-07T04:30:00Z",
                age_hours: 1,
                location: "United States",
                remote_status: "remote",
                decision: "strong_match",
                matched_reasons: ["role title matched"],
                review_reasons: [],
                evidence_verified: true,
                release_ready: true,
                warnings: [],
              },
              {
                ordinal: 2,
                title: "Changed role",
                company: "Beta",
                application_link: "https://example.invalid/changed",
                source: "Ashby",
                posted_at: "2026-10-05T04:30:00Z",
                age_hours: 49,
                location: "United States",
                remote_status: "remote",
                decision: "strong_match",
                matched_reasons: [],
                review_reasons: [],
                evidence_verified: false,
                release_ready: false,
                warnings: ["Job or match evidence changed after this review batch was prepared."],
              },
            ],
          },
        },
      }),
    });
  });

  await page.goto("/review");
  await page.getByRole("button", { name: "Load jobs to review" }).click();
  const send = page.getByRole("button", {
    name: "Send 2 jobs to Example client's Sheet",
  });
  await expect(send).toBeDisabled();
  await expect(page.getByText(/At least one kept job is no longer safe/)).toBeVisible();

  await page.getByRole("button", { name: "Exclude held jobs" }).click();
  await expect(
    page.getByRole("button", { name: "Send 1 job to Example client's Sheet" }),
  ).toBeEnabled();
});


test("operator control capabilities are profile-bound and short-lived", () => {
  const capability = issueOperatorCapability(
    "server-secret",
    "ad763a0336d92204",
    1_000_000_000_000,
  );
  expect(capability).not.toBeNull();
  expect(
    verifyOperatorCapability(
      "server-secret",
      "ad763a0336d92204",
      capability ?? "",
      1_000_000_010_000,
    ),
  ).toBe(true);
  expect(
    verifyOperatorCapability(
      "server-secret",
      "0123456789abcdef",
      capability ?? "",
      1_000_000_010_000,
    ),
  ).toBe(false);
  expect(
    verifyOperatorCapability(
      "server-secret",
      "ad763a0336d92204",
      capability ?? "",
      1_000_000_400_001,
    ),
  ).toBe(false);
});

test("Sheet handles hide physical identifiers and expire", () => {
  const url = "https://docs.google.com/spreadsheets/d/private-sheet-id/edit#gid=17";
  const handle = issueSheetHandle(
    "server-secret",
    "ad763a0336d92204",
    url,
    1_000_000_000_000,
  );
  expect(handle).not.toBeNull();
  expect(handle).not.toContain("private-sheet-id");
  expect(handle).not.toContain("gid=17");
  expect(
    readSheetHandle(
      "server-secret",
      handle ?? "",
      1_000_000_010_000,
    ),
  ).toEqual({
    profile_id: "ad763a0336d92204",
    sheet_url: url,
  });
  expect(
    readSheetHandle(
      "server-secret",
      handle ?? "",
      1_000_000_700_001,
    ),
  ).toBeNull();
});


test("Add Client wizard inspects Sheet and creates a client without internal IDs", async ({
  page,
}) => {
  let operation = "";
  let createPayload: Record<string, unknown> | null = null;
  const inspectRequestId = "33333333-3333-4333-8333-333333333333";
  const createRequestId = "44444444-4444-4444-8444-444444444444";

  // The capability check is read-only and deliberately unavailable in this fixture.
  // It must never be mistaken for an onboarding operation or receipt poll.
  await page.route("**/api/onboarding/google", async (route) => {
    expect(route.request().method()).toBe("GET");
    await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ available: false }) });
  });
  await page.route(/\/api\/onboarding(?:\?.*)?$/, async (route) => {
    const url = new URL(route.request().url());
    if (route.request().method() === "POST") {
      const body = route.request().postDataJSON() as {
        operation: string;
        payload: Record<string, unknown>;
      };
      operation = body.operation;
      if (operation === "create_client") createPayload = body.payload;
      await route.fulfill({
        status: 202,
        contentType: "application/json",
        body: JSON.stringify({
          data: {
            state: "queued",
            request_id: operation === "inspect_sheet" ? inspectRequestId : createRequestId,
            control_request_id:
              operation === "inspect_sheet"
                ? "11111111-1111-4111-8111-111111111111"
                : "22222222-2222-4222-8222-222222222222",
          },
        }),
      });
      return;
    }
    expect(route.request().method()).toBe("GET");
    expect(url.searchParams.get("control_request_id")).toBe(
      operation === "inspect_sheet" ? "11111111-1111-4111-8111-111111111111" : "22222222-2222-4222-8222-222222222222",
    );
    if (operation === "inspect_sheet") {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          data: {
            state: "ready",
            operation, request_id: inspectRequestId,
            control_request_id: "11111111-1111-4111-8111-111111111111",
            result: {
              tabs: ["Jobs", "Archive"],
              selected_tab: "Jobs",
              headers: ["Role", "Company", "URL", "Source"],
              proposed_mapping: {
                "Job Title": "Role",
                "Company Name": "Company",
                "Job Link": "URL",
                "Job Platform": "Source",
              },
              missing_required_fields: [],
            },
          },
        }),
      });
      return;
    }
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        data: {
          state: "ready",
          operation, request_id: createRequestId,
          control_request_id: "22222222-2222-4222-8222-222222222222",
          result: {
            client_name: "Acme Software",
            destination_name: "Acme Software Jobs",
            delivery_mode: "review",
            daily_limit: 250,
            sheet_status: "ready",
            brief_revision: 1,
          },
        },
      }),
    });
  });

  await page.goto("/clients/new");
  await page.getByLabel("Client name").fill("Acme Software");
  await expect(page.getByRole("button", { name: "Continue" })).toBeDisabled();
  await page.getByLabel("Google Sheet URL").fill("https://docs.google.com/spreadsheets/d/sheet123456/edit");
  await page.getByRole("button", { name: "Inspect Sheet" }).click();
  await expect(page.getByText("Sheet tab found · 4 headers")).toBeVisible();
  await page.getByRole("button", { name: "Customize columns" }).click();
  await expect(page.getByLabel("Job title *")).toHaveValue("Role");
  await expect(page.getByLabel("Company *")).toHaveValue("Company");
  await expect(page.getByLabel("Application link *")).toHaveValue("URL");
  // Editing the selected Sheet invalidates a previously successful receipt.
  await page.getByLabel("Google Sheet URL").fill("https://docs.google.com/spreadsheets/d/otherfixture/edit");
  await expect(page.getByRole("button", { name: "Continue" })).toBeDisabled();
  await expect(page.getByText("Sheet tab found · 4 headers")).toHaveCount(0);
  await page.getByLabel("Google Sheet URL").fill("https://docs.google.com/spreadsheets/d/sheet123456/edit");
  await page.getByRole("button", { name: "Inspect Sheet" }).click();
  await expect(page.getByText(/Required columns recognized/)).toBeVisible();
  await page.getByRole("button", { name: "Continue" }).click();

  await page.getByLabel("Role titles").fill("Software Engineer\nBackend Developer");
  await expect(page.getByLabel("Remote")).toBeChecked();
  await page.getByRole("button", { name: "Continue" }).click();

  await page.getByLabel("Daily limit").fill("250");
  await expect(page.getByLabel("Daily reset timezone")).toHaveValue(
    "America/New_York",
  );
  await page.getByLabel("Daily reset timezone").fill("Asia/Kolkata");
  await expect(page.getByText("Review first", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Continue" }).click();

  await expect(page.getByText("Software Engineer, Backend Developer")).toBeVisible();
  await expect(page.getByText("Last 72 hours · undated jobs excluded")).toBeVisible();
  await page.getByRole("button", { name: "Create client" }).click();

  await expect(page.getByRole("heading", { name: "Acme Software is ready" })).toBeVisible();
  await expect(page.getByRole("link", { name: "View sheets", exact: true })).toHaveAttribute(
    "href",
    "/clients",
  );
  expect(createPayload).toMatchObject({
    client_name: "Acme Software",
    criteria: {
      role_titles: ["Software Engineer", "Backend Developer"],
      country: "US",
      work_modes: ["remote"],
      freshness_hours: 72,
    },
    daily_limit: 250,
    delivery_mode: "review",
    timezone: "Asia/Kolkata",
    sheet: {
      tab: "Jobs",
      column_mapping: {
        "Job Title": "Role",
        "Company Name": "Company",
        "Job Link": "URL",
      },
    },
  });
  await expect(page.getByText(/profile_id|client_id|batch_id/i)).toHaveCount(0);
});

test("Add Client wizard stays usable at 320px", async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 800 });
  await page.goto("/clients/new");
  await page.getByLabel("Client name").fill("Mobile Client");
  await expect(page.getByRole("button", { name: "Continue" })).toBeDisabled();
  await expect(page.getByLabel("Google Sheet URL")).toBeVisible();

  const overflow = await page.evaluate(
    () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
  );
  expect(overflow).toBeLessThanOrEqual(1);
  await expect(page.getByRole("heading", { name: "Connect a Google Sheet" })).toBeVisible();
});


test("onboarding backend control reports worker health with a trace reference", async ({ page }) => {
  const controlRequestId = "44444444-4444-4444-8444-444444444444";
  const requestId = "66666666-6666-4666-8666-666666666666";

  await page.route("**/api/onboarding/health", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        data: { ready: true, summary: "Backend preflight passed." },
        meta: { trace_id: "55555555-5555-4555-8555-555555555555" },
      }),
    });
  });
  await page.route("**/api/onboarding", async (route) => {
    const request = route.request();
    if (request.method() !== "POST") {
      await route.fulfill({ status: 404, body: "not found" });
      return;
    }
    expect(request.postDataJSON()).toMatchObject({
      operation: "health_check",
      payload: {},
    });
    await route.fulfill({
      status: 202,
      contentType: "application/json",
      body: JSON.stringify({
        data: { state: "queued", request_id: requestId, control_request_id: controlRequestId },
        meta: { trace_id: controlRequestId },
      }),
    });
  });
  await page.route("**/api/onboarding?*", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        data: {
          state: "ready",
          request_id: requestId, operation: "health_check",
          control_request_id: controlRequestId,
          result: {
            database_status: "connected",
            google_auth_status: "authenticated",
            checked_at: "2026-11-17T15:00:00Z",
          },
        },
        meta: { trace_id: controlRequestId },
      }),
    });
  });

  await page.goto("/clients/new");
  await page.getByRole("button", { name: "Check backend" }).click();
  await expect(
    page.getByText("Backend verified: database and Google authentication are working."),
  ).toBeVisible();
  await expect(page.getByText(controlRequestId)).toBeVisible();
});

for (const staleContainsTarget of [false, true]) {
  test(`one confirmed paused registration displays once with stale target: ${staleContainsTarget}`, async ({ page }) => {
    await page.route("**/api/control/status*", async route => route.fulfill({ json: {
      data: { control_ready: false, inventory: { state: "active" },
        targeted_paused_registration: { kind: "targeted_paused_registration",
          request_id: "01234567-89ab-4cde-8fab-0123456789ab", catalogue_complete: false, controls_available: false,
          profile: { profile_id: "0123456789abcdef", client_name: "Synthetic newly registered client",
            destination_name: "Synthetic Sheet", profile_status: "paused", delivery_mode: "review",
            daily_quota: 1, sheet_status: "ready" },
        },
        operator_snapshot: { complete: false, observed_at: null, confirmed_control_request_id: null,
          state_error: "Full client state not verified", run: null,
          profiles: staleContainsTarget ? [
            { profile_id: "0123456789abcdef", operator_managed: true,
              client_name: "Synthetic newly registered client", destination_name: "Stale Sheet",
              profile_status: "active", delivery_mode: "review", daily_quota: 1, sheet_status: "ready" },
            { profile_id: "fedcba9876543210", operator_managed: true,
              client_name: "Synthetic other client", destination_name: "Other Sheet",
              profile_status: "paused", delivery_mode: "review", daily_quota: 1, sheet_status: "ready" },
          ] : [], truncated: staleContainsTarget },
      },
    }}));
    await page.goto("/clients");
    const targeted = page.getByRole("region", { name: "Confirmed paused registration" });
    await expect(targeted.getByRole("heading", { name: "Synthetic newly registered client" })).toBeVisible();
    await expect(page.getByRole("heading", { name: "Synthetic newly registered client", exact: true })).toHaveCount(1);
    await expect(page.getByText("Stale Sheet", { exact: true })).toHaveCount(0);
    if (staleContainsTarget) {
      await expect(page.getByRole("heading", { name: "Synthetic other client", exact: true })).toBeVisible();
    }
    await expect(targeted.getByText("Paused", { exact: true })).toBeVisible();
    await expect(page.getByText("A saved registration is confirmed below. This is historical evidence, not current delivery activity; live actions remain locked.", { exact: true })).toBeVisible();
    await expect(page.getByText(/active JobSift operation finishes/)).toHaveCount(0);
    await expect(targeted.getByText(/Registration confirmed · Paused at registration · Review first/)).toBeVisible();
    await expect(targeted.getByText(/full client list and controls are still unverified/)).toBeVisible();
    await expect(targeted.getByRole("button")).toHaveCount(0);
    await expect(page.getByRole("heading", { name: "Connected Sheets (total unverified)" })).toBeVisible();
    await page.getByText("Manual sourcing", { exact: true }).click();
    await expect(page.getByRole("button", { name: "Find jobs now" })).toBeDisabled();
    await expect(page.getByText("0123456789abcdef")).toHaveCount(0);
  });
}

test("canonical stored client remains read-only and no paused diagnostic is merged", async ({ page }) => {
  await page.route("**/api/control/status*", async route => route.fulfill({ json: {
    data: { control_ready: false, canonical_display_only: true, inventory: { state: "unverified" },
      canonical_profile_display: { kind: "canonical_profile_display", catalogue_complete: false, controls_available: false,
        observed_at: "2026-12-27T00:00:00Z", profile: { profile_id: "0123456789abcdef",
          client_name: "Synthetic canonical client", destination_name: "Synthetic original Sheet", profile_status: "active",
          delivery_mode: "review", daily_quota: 1, sheet_status: "ready" }},
      operator_snapshot: { complete: false, observed_at: null, confirmed_control_request_id: null,
        state_error: "Full client state not verified", run: null, profiles: [
          { profile_id: "fedcba9876543210", operator_managed: true, client_name: "Stale diagnostic", destination_name: "Stale Sheet" },
        ], truncated: true },
    },
  }}));
  await page.goto("/clients");
  const stored = page.getByRole("region", { name: "Confirmed stored profile" });
  await expect(stored.getByRole("heading", { name: "Synthetic canonical client" })).toBeVisible();
  await expect(stored.getByText("Read-only", { exact: true })).toBeVisible();
  await expect(page.getByText("A stored client configuration is confirmed below. It is read-only; live actions require verified current client state.", { exact: true })).toBeVisible();
  await expect(page.getByText(/active JobSift operation finishes/)).toHaveCount(0);
  await expect(stored.getByText(/not confirmation that sourcing or delivery is running/)).toBeVisible();
  await expect(stored.getByRole("button")).toHaveCount(0);
  await expect(page.getByText("Stale diagnostic", { exact: true })).toHaveCount(0);
  await expect(page.getByRole("heading", { name: "Connected Sheets (total unverified)" })).toBeVisible();
  await page.getByText("Manual sourcing", { exact: true }).click();
  await expect(page.getByRole("button", { name: "Find jobs now" })).toBeDisabled();
});
