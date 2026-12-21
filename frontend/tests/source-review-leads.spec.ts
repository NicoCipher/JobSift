import { execFileSync } from "node:child_process";
import path from "node:path";
import { expect, test } from "@playwright/test";
import { encryptProvisioningPayload } from "../lib/provisioning-crypto";
import {
  mergeSourceReviewSnapshots,
  readSealedSourceReview,
  sanitizeDurableNeedsReviewResponse,
  SEALED_REVIEW_MARKER,
  type SourceReviewLead,
  type SourceReviewSnapshot,
} from "../lib/source-review";

const KEY = Buffer.alloc(32, 0x6b).toString("base64url");
const WRONG_KEY = Buffer.alloc(32, 0x78).toString("base64url");
const NOW_ISO = "2026-12-21T12:00:00+00:00";
const NOW_MS = Date.parse(NOW_ISO);

function twentySixItems(): SourceReviewLead[] {
  const personio: SourceReviewLead[] = Array.from({ length: 25 }, (_, index) => ({
    id: `personio:personio.jobs.personio.de:${2919628 + index}`,
    provider: "personio",
    board: "personio:personio.jobs.personio.de",
    title: `Software Engineer ${index + 1}`,
    url: `https://personio.jobs.personio.de/job/${2919628 + index}`,
    posting_signal: null,
    first_seen_at: NOW_ISO,
    last_seen_at: NOW_ISO,
    review_reason: "needs_original_date_proof",
    expired: false,
    delivery_disposition: "unverified_review_only",
    delivery_eligible: false,
    first_publication_verified: false,
    status: "needs_review",
  }));
  const teamtailor: SourceReviewLead = {
    id: "teamtailor:career.teamtailor.com:8909399",
    provider: "teamtailor",
    board: "teamtailor:career.teamtailor.com",
    title: "Backend Software Engineer",
    url: "https://career.teamtailor.com/jobs/8909399-backend-software-engineer",
    posting_signal: "2026-12-21T02:00:00+00:00",
    first_seen_at: NOW_ISO,
    last_seen_at: NOW_ISO,
    review_reason: "advertised_date_only",
    expired: false,
    delivery_disposition: "unverified_review_only",
    delivery_eligible: false,
    first_publication_verified: false,
    status: "needs_review",
  };
  return [...personio, teamtailor];
}

function makeSnapshot(items: SourceReviewLead[], observedAt = NOW_ISO): SourceReviewSnapshot {
  return {
    version: 1,
    mode: "no_neon_review",
    observed_at: observedAt,
    review_only: true,
    links_published: 0,
    provider_statuses: {
      personio: "reviewed_not_delivery_verified",
      teamtailor: "reviewed_not_delivery_verified",
    },
    items,
  };
}

test("decrypts a real Python-sealed 26-lead log line without leaking plaintext", () => {
  const repoRoot = path.resolve(__dirname, "..", "..");
  const pythonBin = path.join(repoRoot, ".venv", "bin", "python");
  const script = `
import json
from datetime import datetime, UTC, timedelta
from validation.no_neon_discovery.review_links import SEALED_MARKER, build_review_snapshot, seal_review_snapshot
now = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
report = {
    "as_of": now.isoformat(),
    "mode": "no_neon_review",
    "providers": {
        "personio": {
            "board": "personio:personio.jobs.personio.de",
            "status": "reviewed_not_delivery_verified",
            "review_only": [
                {"title": f"Software Engineer {i+1}", "url": f"https://personio.jobs.personio.de/job/{2919628+i}", "posting_signal": None, "review_reason": "needs_original_date_proof"}
                for i in range(25)
            ],
        },
        "teamtailor": {
            "board": "teamtailor:career.teamtailor.com",
            "status": "reviewed_not_delivery_verified",
            "review_only": [
                {"title": "Backend Software Engineer", "url": "https://career.teamtailor.com/jobs/8909399-backend-software-engineer", "posting_signal": (now - timedelta(hours=10)).isoformat(), "review_reason": "advertised_date_only"}
            ],
        },
    },
}
snap = build_review_snapshot(report, now=now)
print(SEALED_MARKER + seal_review_snapshot(snap, "${KEY}"))
`;
  const logLine = execFileSync(pythonBin, ["-c", script], {
    cwd: repoRoot,
    encoding: "utf8",
  }).trim();

  expect(logLine.startsWith(SEALED_REVIEW_MARKER + "v1.")).toBe(true);
  expect(logLine).not.toContain("personio.jobs.personio.de");
  expect(logLine).not.toContain("career.teamtailor.com");
  expect(logLine).not.toContain("Software Engineer");

  const opened = readSealedSourceReview(`2026-12-21T12:00:00Z ${logLine}`, KEY, NOW_MS);
  expect(opened).not.toBeNull();
  expect(opened!.items).toHaveLength(26);
  expect(opened!.links_published).toBe(0);
  expect(opened!.items.every((row) => row.status === "needs_review")).toBe(true);
  expect(opened!.items.every((row) => row.delivery_eligible === false)).toBe(true);
});

test("replaying snapshots keeps expired leads visible in history and excludes Rippling and BambooHR", () => {
  const first = makeSnapshot(twentySixItems());
  const renamed = twentySixItems().map((item) =>
    item.provider === "teamtailor"
      ? {
          ...item,
          url: "https://career.teamtailor.com/jobs/8909399-renamed-backend-role",
          last_seen_at: "2026-12-21T13:00:00+00:00",
        }
      : item,
  );
  const staleAndExcluded: SourceReviewLead[] = [
    {
      ...renamed[0],
      id: "stale-row",
      url: "https://personio.jobs.personio.de/job/9999999",
      posting_signal: "2026-12-17T00:00:00Z",
    },
    {
      ...renamed[0],
      provider: "rippling" as SourceReviewLead["provider"],
      url: "https://ats.rippling.com/acme/jobs/1",
    },
    {
      ...renamed[0],
      provider: "bamboohr" as SourceReviewLead["provider"],
      url: "https://acme.bamboohr.com/careers/1",
    },
  ];
  const second = makeSnapshot([...renamed, ...staleAndExcluded], "2026-12-21T13:00:00+00:00");
  const merged = mergeSourceReviewSnapshots([first, second], Date.parse("2026-12-21T13:00:00+00:00"));
  expect(merged.storage_mode).toBe("transient_sealed_logs");
  expect(merged.history_complete).toBe(false);
  expect(merged.delivery_eligible).toBe(false);
  expect(merged.total).toBe(27);
  expect(merged.active_count).toBe(26);
  expect(merged.expired_count).toBe(1);
  const stale = merged.items.find((item) => item.url === "https://personio.jobs.personio.de/job/9999999");
  expect(stale?.expired).toBe(true);
  expect(stale?.delivery_eligible).toBe(false);
  const teamtailor = merged.items.filter((item) => item.provider === "teamtailor");
  expect(teamtailor).toHaveLength(1);
  expect(teamtailor[0].url).toBe("https://career.teamtailor.com/jobs/8909399-renamed-backend-role");
  expect(teamtailor[0].first_seen_at).toBe(new Date(NOW_MS).toISOString());
});

test("durable private store response keeps >72h leads across >10 runs and rejects delivery flags", () => {
  const later = Date.parse("2026-12-25T12:00:00Z");
  const payload = sanitizeDurableNeedsReviewResponse(
    {
      storage_mode: "durable_private_store",
      history_complete: true,
      observed_at: NOW_ISO,
      runs_recorded: 14,
      total: 26,
      active_count: 0,
      expired_count: 26,
      provider_statuses: { personio: "reviewed_not_delivery_verified" },
      delivery_eligible: false,
      items: twentySixItems().map((item) => ({ ...item, expired: false, seen_count: 2 })),
    },
    later,
  );
  expect(payload.storage_mode).toBe("durable_private_store");
  expect(payload.history_complete).toBe(true);
  expect(payload.runs_recorded).toBe(14);
  expect(payload.active_count).toBe(0);
  expect(payload.expired_count).toBe(26);
  expect(payload.items).toHaveLength(26);
  expect(payload.items.every((item) => item.expired)).toBe(true);
  expect(payload.items.every((item) => item.delivery_eligible === false)).toBe(true);

  expect(() =>
    sanitizeDurableNeedsReviewResponse(
      {
        storage_mode: "durable_private_store",
        history_complete: true,
        observed_at: NOW_ISO,
        delivery_eligible: false,
        items: [{ ...twentySixItems()[0], delivery_eligible: true }],
      },
      later,
    ),
  ).toThrow();
});

test("rejects wrong keys, tampered envelopes, ambiguous markers, and delivery claims", () => {
  const valid = makeSnapshot(twentySixItems().slice(0, 1));
  const envelope = encryptProvisioningPayload(KEY, JSON.stringify(valid));
  expect(envelope).toBeTruthy();

  expect(() => readSealedSourceReview(`${SEALED_REVIEW_MARKER}${envelope}`, WRONG_KEY, NOW_MS)).toThrow();
  expect(() => readSealedSourceReview(`${SEALED_REVIEW_MARKER}${envelope}x`, KEY, NOW_MS)).toThrow();
  expect(() =>
    readSealedSourceReview(
      `${SEALED_REVIEW_MARKER}${envelope}\n${SEALED_REVIEW_MARKER}${envelope}`,
      KEY,
      NOW_MS,
    ),
  ).toThrow();

  const claimedDeliverable = encryptProvisioningPayload(
    KEY,
    JSON.stringify({
      ...valid,
      items: [{ ...valid.items[0], delivery_eligible: true }],
    }),
  );
  expect(() =>
    readSealedSourceReview(`${SEALED_REVIEW_MARKER}${claimedDeliverable}`, KEY, NOW_MS),
  ).toThrow();
});

test("Review page renders current and expired history with filters, transient notice, and no delivery actions", async ({
  page,
}) => {
  test.skip(process.env.NEXT_PUBLIC_JOBSIFT_OPERATOR === "1", "Runs in isolated fixture mode.");
  const leads = twentySixItems().map((item, idx) =>
    idx === 0 ? { ...item, expired: true, seen_count: 3 } : item,
  );
  let failSourceReview = false;
  let storageMode: "durable_private_store" | "transient_sealed_logs" = "transient_sealed_logs";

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
            complete: true,
            observed_at: NOW_ISO,
            confirmed_control_request_id: null,
            state_error: null,
            run: null,
            profiles: [],
            truncated: false,
          },
        },
      }),
    }),
  );

  await page.route("**/api/control/source-review**", (route) =>
    route.fulfill(
      failSourceReview
        ? {
            status: 502,
            contentType: "application/json",
            body: JSON.stringify({ error: { message: "Temporary source review outage" } }),
          }
        : {
            status: 200,
            contentType: "application/json",
            body: JSON.stringify({
              data: {
                storage_mode: storageMode,
                history_complete: storageMode === "durable_private_store",
                observed_at: NOW_ISO,
                runs_recorded: 12,
                total: 26,
                active_count: 25,
                expired_count: 1,
                provider_statuses: {
                  personio: "reviewed_not_delivery_verified",
                  teamtailor: "reviewed_not_delivery_verified",
                },
                items: leads,
                delivery_eligible: false,
              },
            }),
          },
    ),
  );

  await page.goto("/review");
  await expect(page.getByRole("heading", { name: "Nothing needs your approval right now" })).toBeVisible();

  const panel = page.locator('[data-review-scope="unverified-leads"]');
  await expect(panel.getByRole("heading", { name: /Needs Review/ })).toBeVisible();
  await expect(panel).toContainText("cannot be sent to client Sheets");
  await expect(panel).toContainText("Temporary history only");
  await expect(panel.locator("article.review-job")).toHaveCount(26);
  await expect(panel.locator(".status.needs_review")).toHaveCount(26);
  await expect(panel.locator(".status.expired")).toHaveCount(1);
  await expect(panel).toContainText("Seen 3 times");

  await panel.getByRole("button", { name: /Expired >72h/ }).click();
  await expect(panel.locator("article.review-job")).toHaveCount(1);
  await panel.getByRole("button", { name: /Current ≤72h/ }).click();
  await expect(panel.locator("article.review-job")).toHaveCount(25);
  await panel.getByRole("button", { name: /All history/ }).click();
  await expect(panel.locator("article.review-job")).toHaveCount(26);

  const openLinks = panel.getByRole("link", { name: "Open job" });
  await expect(openLinks).toHaveCount(26);
  const hrefs = await openLinks.evaluateAll((els) => els.map((el) => el.getAttribute("href")));
  expect(new Set(hrefs).size).toBe(26);
  expect(hrefs).toContain("https://career.teamtailor.com/jobs/8909399-backend-software-engineer");
  expect(hrefs).toContain("https://personio.jobs.personio.de/job/2919628");
  expect(hrefs).toContain("https://personio.jobs.personio.de/job/2919652");
  await expect(panel.getByRole("button", { name: /Send|Approve|Deliver/i })).toHaveCount(0);

  storageMode = "durable_private_store";
  await panel.getByRole("button", { name: "Refresh leads" }).click();
  await expect(panel).not.toContainText("Temporary history only");

  failSourceReview = true;
  await panel.getByRole("button", { name: "Refresh leads" }).click();
  await expect(panel.locator(".operator-notice[data-tone=error]")).toContainText(
    "Temporary source review outage",
  );
});
