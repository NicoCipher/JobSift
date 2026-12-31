import { expect, test } from "@playwright/test";
import { NextRequest } from "next/server";
import { GET } from "../app/api/control/status/route";
import { issueOwnerSession, OWNER_COOKIE } from "../lib/owner-auth";

test("owner control status uses the exact rerun attempt, not cached evidence from a prior attempt", async () => {
  const oldFetch = globalThis.fetch;
  const oldNow = Date.now;
  Date.now = () => Date.parse("2026-12-24T12:00:00Z");
  const names = ["JOBSIFT_GITHUB_TOKEN", "JOBSIFT_REQUIRE_OWNER_AUTH",
    "JOBSIFT_OWNER_SESSION_SECRET", "JOBSIFT_OWNER_ACCESS_KEY_SHA256"] as const;
  const old = names.map((name) => process.env[name]);
  const secret = Buffer.alloc(32, 47);
  const runId = 981410;
  const requestId = "11111111-1111-4111-8111-111111111111";
  const profileId = "9182736455abcdef";
  const base = "https://github.com/NicoCipher/JobSift/actions/runs/";
  process.env.JOBSIFT_GITHUB_TOKEN = "fixture-github-token";
  process.env.JOBSIFT_REQUIRE_OWNER_AUTH = "1";
  process.env.JOBSIFT_OWNER_SESSION_SECRET = secret.toString("base64url");
  process.env.JOBSIFT_OWNER_ACCESS_KEY_SHA256 = "0".repeat(64);
  let attempt = 1;
  let includeAttempt = true;
  let evidenceReads = 0;
  const paths: string[] = [];
  const updated = () => `2026-12-24T09:0${attempt}:00Z`;
  globalThis.fetch = async (input) => {
    const url = String(input);
    paths.push(url);
    if (url.includes("/runs?per_page=8") || url.includes("/runs?event=")) {
      const rows = url.includes("/refresh-live-inventory.yml/") ? [{
        id: runId, ...(includeAttempt ? { run_attempt: attempt } : {}), run_number: 10, event: "workflow_dispatch",
        head_branch: "main", display_title: "JobSift inventory control · " + requestId,
        status: "completed", conclusion: attempt === 3 ? "failure" : "success",
        created_at: "2026-12-24T09:00:00Z", updated_at: updated(),
        html_url: base + runId, head_sha: "a".repeat(40),
      }] : [];
      return Response.json({ workflow_runs: rows, total_count: rows.length });
    }
    if (url.includes("/actions/workflows/")) return Response.json({ name: "Fixture", state: "active" });
    // Old and attempt-specific routes are both supplied to reproduce the original failure.
    if (url.includes(`/actions/runs/${runId}/jobs?`) || url.includes(`/actions/runs/${runId}/attempts/${attempt}/jobs?`)) {
      evidenceReads++;
      return Response.json({ jobs: attempt === 3 ? [] : [
        { id: 920000 + attempt, name: "operator-snapshot", status: "completed", conclusion: "success" },
        { id: 930000 + attempt, name: "persist-and-deliver", status: "completed", conclusion: "success" },
      ] });
    }
    if (url.endsWith(`/actions/jobs/${920000 + attempt}/logs`)) {
      evidenceReads++;
      return new Response("JOBSIFT_OPERATOR_STATE=" + JSON.stringify({
        schema_version: "operator-state-v1", observed_at: updated(), control_request_id: requestId,
        profiles: [{ profile_id: profileId, profile_status: attempt === 1 ? "paused" : "active",
          operator_managed: true, daily_quota: attempt === 1 ? 10 : 20,
          delivered_today: 3, receipt_confirmed_links: attempt === 1 ? 2 : 4, receipt_report_complete: true,
          delivery_report_window_start: "2026-12-23T23:00:00Z", delivery_report_window_end: "2026-12-24T23:00:00Z" }], truncated: false,
      }));
    }
    if (url.endsWith(`/actions/jobs/${930000 + attempt}/logs`)) {
      evidenceReads++;
      return new Response(JSON.stringify({ profiles: [{ profile_id: profileId, client_funnel: {
        overall: { retained_evaluated: attempt * 10 }, delivery: { selected_count: attempt },
      }}]}));
    }
    throw new Error("Unexpected fixture route");
  };
  const route = `http://localhost:3000/api/control/status?control_request_id=${requestId}`;
  const signed = new NextRequest(route, { headers: {
    cookie: OWNER_COOKIE + "=" + issueOwnerSession(secret),
  }});
  try {
    const load = async () => {
      const response = await GET(signed);
      expect(response.status).toBe(200);
      const text = await response.text();
      expect(text).not.toContain("fixture-github-token");
      return JSON.parse(text).data.operator_snapshot;
    };
    const first = await load();
    expect(first.complete).toBe(true);
    expect(first.confirmed_control_request_id).toBe(requestId);
    expect(first.profiles[0]).toMatchObject({ profile_status: "paused", daily_quota: 10,
      delivered_today: 3, delivery_report: {confirmedLinks:2,complete:true,windowStart:"2026-12-23T23:00:00.000Z",windowEnd:"2026-12-24T23:00:00.000Z"},
      client_funnel: { overall: { retained_evaluated: 10 }, delivery: { selected_count: 1 } } });
    const firstReads = evidenceReads;
    await load();
    expect(evidenceReads).toBe(firstReads); // Same completed attempt is cached.

    attempt = 2;
    const second = await load();
    expect(second.complete).toBe(true);
    expect(second.observed_at).toBe("2026-12-24T09:02:00.000Z");
    expect(second.confirmed_control_request_id).toBe(requestId);
    expect(second.confirmed_run).toMatchObject({ run_attempt: 2, url: base + runId + "/attempts/2" });
    expect(second.profiles[0]).toMatchObject({ profile_status: "active", daily_quota: 20, delivery_report:null,
      client_funnel: { overall: { retained_evaluated: 20 }, delivery: { selected_count: 2 } } });
    expect(paths.some((url) => url.includes(`/attempts/2/jobs?`))).toBe(true);
    const secondReads = evidenceReads;
    await load();
    expect(evidenceReads).toBe(secondReads);

    attempt = 3;
    const third = await load();
    expect(third.complete).toBe(false);
    expect(third.confirmed_control_request_id).toBeNull();
    expect(third.confirmed_run).toBeNull();
    expect(third.profiles).toEqual([]);

    // No attempt identity: preserve legacy read support, but never cache it
    // as proof of the exact completed attempt.
    attempt = 4;
    includeAttempt = false;
    const legacy = await load();
    expect(legacy.complete).toBe(true);
    const legacyReads = evidenceReads;
    await load();
    expect(evidenceReads).toBeGreaterThan(legacyReads);

  } finally {
    globalThis.fetch = oldFetch;
    Date.now = oldNow;
    names.forEach((name, i) => {
      if (old[i] === undefined) delete process.env[name];
      else process.env[name] = old[i];
    });
  }
});
