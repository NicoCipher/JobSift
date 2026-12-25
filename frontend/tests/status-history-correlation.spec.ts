import { expect, test } from "@playwright/test";
import { NextRequest } from "next/server";
import { GET as status } from "../app/api/control/status/route";
import { issueOwnerSession, OWNER_COOKIE } from "../lib/owner-auth";
import { noEffectControlResult } from "../lib/operator-response";

const id = "11111111-1111-4111-8111-111111111111";
const other = "22222222-2222-4222-8222-222222222222";
const root = "https://github.com/NicoCipher/JobSift/actions/runs/";
const keys = ["JOBSIFT_GITHUB_TOKEN", "JOBSIFT_REQUIRE_OWNER_AUTH", "JOBSIFT_OWNER_SESSION_SECRET",
  "JOBSIFT_OWNER_ACCESS_KEY_SHA256"] as const;
const scenarios = ["eighth", "ninth", "duplicate", "foreign", "scheduled_title", "unrelated", "malformed_title",
  "missing_attempt", "failed_lookup", "incomplete_window", "no_request", "older_success", "older_running",
  "unreadable_with_current", "large_lifetime_history", "window_boundary", "outside_window", "malformed_date", "recent_duplicate", "recent_incomplete", "recent_failed", "unrelated_duplicate", "snapshot_only", "partial_jobs", "duplicate_jobs", "foreign_jobs", "missing_job_count", "rerun", "cross_workflow_duplicate", "snapshot_duplicate", "snapshot_failed", "foreign_plan", "foreign_attempt", "duplicate_stage", "snapshot_foreign_stage"] as const;

for (const scenario of scenarios) {
  test(`bounded exact request history: ${scenario}`, async () => {
    const previous = globalThis.fetch;
    const previousNow = Date.now;
    Date.now = () => Date.parse("2026-12-24T12:00:00Z");
    const old = keys.map((name) => process.env[name]);
    const secret = Buffer.alloc(32, 55);
    process.env.JOBSIFT_GITHUB_TOKEN = "fixture-private-token";
    process.env.JOBSIFT_REQUIRE_OWNER_AUTH = "1";
    process.env.JOBSIFT_OWNER_SESSION_SECRET = secret.toString("base64url");
    process.env.JOBSIFT_OWNER_ACCESS_KEY_SHA256 = "0".repeat(64);
    const targetId = 987000 + scenarios.indexOf(scenario) * 50;
    const succeeded = ["older_success", "snapshot_only", "snapshot_duplicate", "snapshot_failed", "snapshot_foreign_stage"].includes(scenario);
    const attempt = succeeded || scenario === "rerun" ? 2 : 1;
    const recentTarget = ["eighth", "recent_duplicate", "recent_incomplete", "recent_failed", "snapshot_only", "snapshot_duplicate", "snapshot_failed", "snapshot_foreign_stage"].includes(scenario);
    const currentId = targetId + 20;
    const currentSnapshot = scenario === "older_success" || scenario === "unreadable_with_current";
    const target = {
      id: targetId, run_attempt: attempt, run_number: 83, event: "workflow_dispatch", head_branch: "main",
      display_title: "JobSift inventory control · " + id, status: "completed", conclusion: succeeded ? "success" : "failure",
      created_at: scenario === "window_boundary" ? "2026-12-10T12:00:00Z"
        : scenario === "outside_window" ? "2026-12-10T11:59:59Z" : "2026-12-24T09:00:00Z",
      updated_at: "2026-12-24T09:02:00Z", html_url: root + targetId, head_sha: "a".repeat(40),
    };
    const queued = Array.from({ length: recentTarget ? 7 : 8 }, (_, i) => ({
      ...target, id: targetId + i + 1, event: "schedule", display_title: "Scheduled fixture", status: "queued", conclusion: null,
      updated_at: "2026-12-24T10:00:00Z", created_at: "2026-12-24T10:00:00Z",
    }));
    const latest = { ...target, id: currentId, event: "workflow_dispatch", display_title: "Other operation", conclusion: "success",
      created_at: "2026-12-24T10:00:00Z", updated_at: "2026-12-24T10:02:00Z", html_url: root + currentId };
    const hiddenOld = { ...target, id: targetId + 30, display_title: "Unrelated private historical title", conclusion: "success",
      created_at: "2026-12-24T08:00:00Z", updated_at: "2026-12-24T08:02:00Z" };
    let nextJob = targetId + 50;
    const completed = (name: string, conclusion: string) => ({ id: nextJob++, run_id: targetId, run_attempt: attempt, name, status: "completed", conclusion });
    const calls: string[] = [];
    const inventoryHistory = () => {
      switch (scenario) {
        case "foreign": return [{ ...target, head_branch: "feature/fixture" }];
        case "scheduled_title": return [{ ...target, event: "schedule" }];
        case "unrelated": return [{ ...target, display_title: "JobSift inventory control · " + other }];
        case "malformed_title": return [{ ...target, display_title: "JobSift inventory control · SECRET_TITLE_FRAGMENT" }];
        case "missing_attempt": return [{ ...target, run_attempt: null }];
        case "older_running": return [{ ...target, status: "in_progress", conclusion: null }];
        case "large_lifetime_history": return [target, hiddenOld, ...Array.from({ length: 96 }, (_, i) => ({
          ...hiddenOld, id: targetId + 100 + i, created_at: "2026-11-20T12:00:00Z", updated_at: "2026-11-20T12:01:00Z" }))];
        case "recent_incomplete":
        case "incomplete_window": return [target, ...Array.from({ length: 33 }, (_, i) => ({
          ...hiddenOld, id: targetId + 100 + i }))];
        case "unrelated_duplicate": return [target, hiddenOld, hiddenOld];
        case "snapshot_only":
        case "snapshot_duplicate":
        case "snapshot_failed": return [{ ...target, display_title: "Other operation" }];
        case "malformed_date": return [target, { ...hiddenOld, created_at: "2026-02-30T09:00:00Z" }];
        default: return [target, hiddenOld];
      }
    };
    globalThis.fetch = async (input, init) => {
      const url = String(input); calls.push(url);
      expect(init?.method ?? "GET").toBe("GET");
      if (url.endsWith("/runs?per_page=8")) return Response.json({ workflow_runs:
        url.includes("/refresh-live-inventory.yml/") ? (recentTarget ? [...queued, scenario.startsWith("snapshot_") && scenario !== "snapshot_foreign_stage" ? { ...target, display_title: "Other operation" } : target] : queued)
          : url.includes("/configure-client-delivery-profile.yml/") && currentSnapshot ? [latest, hiddenOld] : [] });
      if (url.includes("/runs?event=workflow_dispatch&branch=main&per_page=32&created=")) {
        const params = new URL(url).searchParams;
        expect(params.get("created")).toBe("2026-12-10T12:00:00Z..2026-12-24T12:00:00Z");
        if (url.includes("/refresh-live-inventory.yml/")) {
          const [start, end] = params.get("created")!.split("..");
          const lifetime = inventoryHistory();
          const recent = scenario === "malformed_date" ? lifetime : lifetime.filter((run) =>
            Date.parse(run.created_at) >= Date.parse(start) && Date.parse(run.created_at) <= Date.parse(end));
          if (scenario === "large_lifetime_history") {
            expect(lifetime).toHaveLength(98);
            expect(recent).toHaveLength(2);
          }
          if (["incomplete_window", "recent_incomplete"].includes(scenario)) expect(recent).toHaveLength(34);
          return Response.json({ total_count: recent.length, workflow_runs: recent.slice(0, 32) });
        }
        if (url.includes("/client-delivery-control.yml/")) {
          if (["failed_lookup", "unreadable_with_current", "recent_failed", "snapshot_failed"].includes(scenario)) return new Response("SECRET_UPSTREAM_BODY", { status: 503 });
          const workflow_runs = ["duplicate", "recent_duplicate", "snapshot_duplicate"].includes(scenario) ? [{ ...target, id: targetId + 31,
            display_title: "JobSift client control · " + id }, ...(scenario === "snapshot_duplicate" ? [{ ...target, id: targetId + 32, display_title: "JobSift client control · " + id }] : [])]
            : scenario === "cross_workflow_duplicate" ? [{ ...hiddenOld, display_title: "Other operation" }] : [];
          return Response.json({ total_count: workflow_runs.length, workflow_runs });
        }
        throw new Error("unexpected workflow history scope");
      }
      if (url.includes("/actions/workflows/")) return Response.json({ name: "Fixture", state: "disabled_manually" });
      if (url.includes(`/actions/runs/${targetId}/attempts/${attempt}/jobs?`)) {
        const jobs = succeeded ? [{ ...completed("operator-snapshot", "success"), id: targetId + 42 }]
          : [completed("plan", "failure"), completed("persist-and-deliver", "skipped"), completed("operator-snapshot", "skipped")];
        if (scenario === "partial_jobs") {
          while (jobs.length < 100) jobs.push(completed("collect (" + jobs.length + ")", "skipped"));
        }
        if (scenario === "duplicate_jobs") jobs[1].id = jobs[0].id;
        if (scenario === "foreign_jobs") jobs[1].run_id = targetId + 1;
        if (scenario === "foreign_plan") jobs[0].run_id = targetId + 1;
        if (scenario === "foreign_attempt") jobs[0].run_attempt = attempt + 1;
        if (scenario === "duplicate_stage") jobs.push(completed("plan", "success"));
        if (scenario === "snapshot_foreign_stage") jobs.push({ ...completed("plan", "success"), run_id: targetId + 1 });
        return Response.json({ jobs, ...(scenario === "missing_job_count" ? {} : { total_count: scenario === "partial_jobs" ? 101 : jobs.length }) });
      }
      if (url.includes(`/actions/runs/${currentId}/attempts/${attempt}/jobs?`)) return Response.json({ jobs: [
        { ...completed("configure", "success"), id: targetId + 43, run_id: currentId }] });
      if (url.endsWith(`/actions/jobs/${targetId + 42}/logs`)) return new Response("JOBSIFT_OPERATOR_STATE=" + JSON.stringify({
        schema_version: "operator-state-v1", observed_at: "2026-12-24T09:02:00Z", control_request_id: id, profiles: [], truncated: false }));
      if (url.endsWith(`/actions/jobs/${targetId + 43}/logs`)) return new Response("JOBSIFT_OPERATOR_STATE=" + JSON.stringify({
        schema_version: "operator-state-v1", observed_at: "2026-12-24T10:02:00Z", control_request_id: other, profiles: [], truncated: false }));
      throw new Error("unexpected fixture endpoint");
    };
    try {
      const signed = { cookie: OWNER_COOKIE + "=" + issueOwnerSession(secret) };
      const query = scenario === "no_request" ? "" : `?control_request_id=${id}`;
      const response = await status(new NextRequest("http://localhost:3000/api/control/status" + query, { headers: signed }));
      expect(response.status).toBe(200);
      const text = await response.text();
      expect(text).not.toContain("fixture-private-token");
      expect(text).not.toContain("SECRET_UPSTREAM_BODY");
      expect(text).not.toContain("SECRET_TITLE_FRAGMENT");
      expect(text).not.toContain("Unrelated private historical title");
      const snapshot = JSON.parse(text).data.operator_snapshot;
      const historyReads = calls.filter((url) => url.includes("/runs?event="));
      const targetEvidence = calls.filter((url) => url.includes(`/actions/runs/${targetId}/`));
      expect(historyReads.length).toBe(scenario === "no_request" ? 0 : 2);
      expect(calls.some((url) => url.includes(`/actions/runs/${hiddenOld.id}/`))).toBe(false);
      if (["eighth", "ninth", "large_lifetime_history", "window_boundary", "partial_jobs", "missing_job_count", "rerun"].includes(scenario)) {
        expect(snapshot.control_trace_lookup).toBe("bounded_match");
        expect(snapshot.control_trace).toMatchObject({ control_request_id: id, run_id: targetId, run_attempt: attempt,
          url: root + targetId + "/attempts/" + attempt, code: "INVENTORY_PLAN_FAILED", no_effect: ["eighth", "ninth", "large_lifetime_history", "window_boundary"].includes(scenario) });
        expect(Boolean(noEffectControlResult(snapshot.control_trace, id))).toBe(["eighth", "ninth", "large_lifetime_history", "window_boundary"].includes(scenario));
        expect(targetEvidence).toHaveLength(1);
      } else if (["duplicate_jobs", "foreign_jobs", "foreign_plan", "foreign_attempt", "duplicate_stage"].includes(scenario)) {
        expect(snapshot.control_trace_lookup).toBe("bounded_match");
        expect(snapshot.control_trace).toMatchObject({ control_request_id: id, run_id: targetId, run_attempt: attempt,
          code: "CONTROL_RESULT_UNCONFIRMED", stage: "operator_snapshot", no_effect: false });
        expect(noEffectControlResult(snapshot.control_trace, id)).toBeNull();
        expect(snapshot.confirmed_control_request_id).toBeNull();
        expect(targetEvidence).toHaveLength(1);
        expect(calls.filter((url) => url.endsWith("/logs"))).toHaveLength(0);
      } else if (scenario === "snapshot_foreign_stage") {
        expect(snapshot.control_trace_lookup).toBe("bounded_match");
        expect(snapshot.control_trace).toMatchObject({ code: "CONTROL_RESULT_UNCONFIRMED", no_effect: false });
        expect(snapshot.confirmed_control_request_id).toBeNull();
        expect(snapshot.complete).toBe(true);
        expect(snapshot.control_request_id).toBe(id);
        expect(calls.filter((url) => url.endsWith("/logs"))).toEqual(["https://api.github.com/repos/NicoCipher/JobSift/actions/jobs/" + (targetId + 42) + "/logs"]);
      } else if (scenario === "older_running") {
        expect(snapshot.control_trace_lookup).toBe("bounded_match");
        expect(snapshot.control_trace).toMatchObject({ run_id: targetId, run_attempt: attempt,
          status: "in_progress", conclusion: null, url: root + targetId + "/attempts/" + attempt });
        expect(noEffectControlResult(snapshot.control_trace, id)).toBeNull();
        expect(snapshot.confirmed_control_request_id).toBeNull();
        expect(targetEvidence).toHaveLength(0);
      } else if (scenario === "older_success") {
        expect(snapshot.control_trace_lookup).toBe("bounded_match");
        expect(snapshot.confirmed_control_request_id).toBe(id);
        expect(snapshot.confirmed_run).toMatchObject({ run_attempt: 2, url: root + targetId + "/attempts/2" });
        expect(snapshot.control_trace).toMatchObject({ run_id: targetId, code: "CONTROL_RESULT_VERIFIED", no_effect: false });
        expect(snapshot.run.id).toBe(currentId);
        expect(snapshot.observed_at).toBe("2026-12-24T10:02:00.000Z");
        expect(snapshot.control_request_id).toBe(other);
        expect(targetEvidence).toHaveLength(1);
      } else {
        const expected = scenario === "no_request" ? undefined : ["duplicate", "recent_duplicate", "snapshot_duplicate"].includes(scenario) ? "ambiguous"
          : ["incomplete_window", "recent_incomplete"].includes(scenario) ? "bounded_window_exhausted"
          : ["missing_attempt", "failed_lookup", "unreadable_with_current", "malformed_date", "foreign", "scheduled_title", "recent_failed", "unrelated_duplicate", "cross_workflow_duplicate", "snapshot_failed"].includes(scenario) ? "metadata_unavailable" : "bounded_not_found";
        expect(snapshot.control_trace_lookup).toBe(expected);
        expect(snapshot.control_trace).toBeNull();
        expect(snapshot.confirmed_control_request_id).toBeNull();
        expect(noEffectControlResult(snapshot.control_trace, id)).toBeNull();
        expect(targetEvidence).toHaveLength(scenario.startsWith("snapshot_") ? 2 : recentTarget ? 1 : 0);
        if (scenario.startsWith("snapshot_")) {
          expect(snapshot.complete).toBe(true);
          expect(snapshot.control_request_id).toBe(id);
        }
        if (currentSnapshot) expect(snapshot.run.id).toBe(currentId);
      }
    } finally {
      globalThis.fetch = previous;
      Date.now = previousNow;
      old.forEach((value, i) => { if (value === undefined) delete process.env[keys[i]]; else process.env[keys[i]] = value; });
    }
  });
}


test("invalid or unsigned request never opens control history", async () => {
  const previous = globalThis.fetch;
  const old = keys.map((name) => process.env[name]);
  const secret = Buffer.alloc(32, 55);
  process.env.JOBSIFT_GITHUB_TOKEN = "fixture-private-token";
  process.env.JOBSIFT_REQUIRE_OWNER_AUTH = "1";
  process.env.JOBSIFT_OWNER_SESSION_SECRET = secret.toString("base64url");
  process.env.JOBSIFT_OWNER_ACCESS_KEY_SHA256 = "0".repeat(64);
  let reads = 0;
  globalThis.fetch = async () => { reads++; throw new Error("No history access allowed"); };
  try {
    const signed = { cookie: OWNER_COOKIE + "=" + issueOwnerSession(secret) };
    expect((await status(new NextRequest("http://localhost:3000/api/control/status?control_request_id=SECRET_MALFORMED", { headers: signed }))).status).toBe(400);
    expect((await status(new NextRequest(`http://localhost:3000/api/control/status?control_request_id=${id}`))).status).toBe(401);
    expect(reads).toBe(0);
  } finally {
    globalThis.fetch = previous;
    old.forEach((value, i) => { if (value === undefined) delete process.env[keys[i]]; else process.env[keys[i]] = value; });
  }
});
