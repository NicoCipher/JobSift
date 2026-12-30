import { expect, test } from "@playwright/test";
import { NextRequest } from "next/server";
import { POST as dispatch } from "../app/api/control/dispatch/route";
import { GET as status } from "../app/api/control/status/route";
import { issueOwnerSession, OWNER_COOKIE } from "../lib/owner-auth";
import { controlTraceMessage, noEffectControlResult, readControlTrace } from "../lib/operator-response";

const id = "11111111-1111-4111-8111-111111111111";
const other = "22222222-2222-4222-8222-222222222222";
const profileId = "0123456789abcdef";
const root = "https://github.com/NicoCipher/JobSift/actions/runs/";

for (const scenario of [
  "plan_failed", "no_work", "plan_failed_missing_persist", "worker_setup_failed",
  "worker_failed", "unrelated_title", "duplicate_title", "backup_title",
  "malformed_title", "foreign_branch", "missing_attempt", "running",
] as const) {
  test(`exact owner dispatch terminal trace: ${scenario}`, async () => {
    const previousFetch = globalThis.fetch;
    const oldNow = Date.now;
    Date.now = () => Date.parse("2026-12-24T13:00:00Z");
    const keys = ["JOBSIFT_GITHUB_TOKEN", "JOBSIFT_REQUIRE_OWNER_AUTH",
      "JOBSIFT_OWNER_SESSION_SECRET", "JOBSIFT_OWNER_ACCESS_KEY_SHA256",
      "JOBSIFT_OPERATOR_PROFILES"] as const;
    const old = keys.map((key) => process.env[key]);
    const secret = Buffer.alloc(32, 55);
    process.env.JOBSIFT_GITHUB_TOKEN = "fixture-secret-token";
    process.env.JOBSIFT_REQUIRE_OWNER_AUTH = "1";
    process.env.JOBSIFT_OWNER_SESSION_SECRET = secret.toString("base64url");
    process.env.JOBSIFT_OWNER_ACCESS_KEY_SHA256 = "0".repeat(64);
    process.env.JOBSIFT_OPERATOR_PROFILES = profileId;
    const isDelivery = scenario.startsWith("worker_");
    const workflow = isDelivery ? "client-delivery-control.yml" : "refresh-live-inventory.yml";
    const requestRunId = 870001 + [
      "plan_failed", "no_work", "plan_failed_missing_persist", "worker_setup_failed", "worker_failed",
      "unrelated_title", "duplicate_title", "backup_title", "malformed_title", "foreign_branch", "missing_attempt", "running",
    ].indexOf(scenario);
    const prefix = isDelivery ? "JobSift client control · " : "JobSift inventory control · ";
    let dispatches = 0;
    let reads = 0;
    let logs = 0;
    let opaqueSent = "";
    const attempt = scenario === "missing_attempt" ? undefined : 1;
    const title = scenario === "backup_title" ? "JobSift backup timer " + id
      : scenario === "unrelated_title" ? prefix + other
      : scenario === "malformed_title" ? prefix + "private-malformed-title"
      : prefix + id;
    const conclusion = scenario === "no_work" ? "success" : scenario === "running" ? null : "failure";
    const run = {
      id: requestRunId, run_attempt: attempt, run_number: 83, event: "workflow_dispatch",
      head_branch: scenario === "foreign_branch" ? "feature/fixture" : "main",
      display_title: title, status: scenario === "running" ? "queued" : "completed", conclusion,
      created_at: "2026-12-24T12:00:00Z", updated_at: "2026-12-24T12:02:00Z",
      html_url: root + requestRunId, head_sha: "a".repeat(40),
    };
    const completed = (name: string, conclusion: string) => ({ name, status: "completed", conclusion });
    const jobRows = isDelivery ? [{
      id: 981000, ...completed("control", "failure"),
      steps: [
        completed("Validate persistent runtime", scenario === "worker_setup_failed" ? "failure" : "success"),
        completed("Apply control", scenario === "worker_setup_failed" ? "skipped" : "failure"),
        completed("Emit authoritative operator state", "failure"),
      ],
    }] : [
      completed("plan", scenario === "no_work" ? "success" : "failure"),
      ...(scenario === "plan_failed_missing_persist" ? [] : [completed("persist-and-deliver", "skipped")]),
      completed("operator-snapshot", "skipped"),
    ];
    const jobs = jobRows.map((job, i) => ({ ...job, id: 981000 + i, run_id: requestRunId, run_attempt: attempt }));
    globalThis.fetch = async (input, init) => {
      const url = String(input);
      if (url.endsWith("/dispatches")) {
        expect(init?.method).toBe("POST");
        expect(url).toContain(workflow);
        dispatches++;
        opaqueSent = JSON.parse(String(init?.body)).inputs.control_request_id;
        expect(opaqueSent).toBe(id);
        return new Response(null, { status: 204 });
      }
      expect(init?.method ?? "GET").toBe("GET");
      if (url.endsWith("/runs?per_page=8")) return Response.json({
        workflow_runs: url.includes("/" + workflow + "/")
          ? scenario === "duplicate_title" ? [run, { ...run, id: requestRunId + 100 }] : [run] : [],
      });
      if (url.includes("/runs?event=")) {
        const rows = url.includes("/" + workflow + "/") && scenario !== "foreign_branch" ? [run] : [];
        return Response.json({ total_count: rows.length, workflow_runs: rows });
      }
      if (url.includes("/actions/workflows/")) return Response.json({ name: "Fixture", state: "disabled_manually" });
      if (url.includes("/jobs?per_page=100")) {
        reads++;
        if (attempt) expect(url).toContain("/attempts/1/jobs?");
        return Response.json({ jobs, total_count: jobs.length });
      }
      if (url.endsWith("/logs")) {
        logs++;
        return new Response("private-worker-failure", { status: 404 });
      }
      throw new Error("Unexpected fixture endpoint");
    };
    try {
      const signed = { cookie: OWNER_COOKIE + "=" + issueOwnerSession(secret) };
      const start = await dispatch(new NextRequest("http://localhost:3000/api/control/dispatch", {
        method: "POST", headers: { host: "localhost:3000", origin: "http://localhost:3000", ...signed, "Content-Type": "application/json" },
        body: JSON.stringify(isDelivery ? {
          command: "client-control", operation: "list", control_request_id: id,
        } : {
          command: "inventory-refresh", workday_targets: "1", workday_detail_concurrency: "4",
          yield_extra_budget: "0", control_request_id: id,
        }),
      }));
      expect(start.status).toBe(202);
      expect((await start.json()).data.control_request_id).toBe(id);
      const response = await status(new NextRequest(`http://localhost:3000/api/control/status?control_request_id=${id}`, { headers: signed }));
      expect(response.status).toBe(200);
      const text = await response.text();
      expect(text).not.toContain("fixture-secret-token");
      expect(text).not.toContain("private-worker-failure");
      expect(text).not.toContain("private-malformed-title");
      const snapshot = JSON.parse(text).data.operator_snapshot;
      expect(snapshot.complete).toBe(false);
      expect(snapshot.confirmed_control_request_id).toBeNull();
      expect(dispatches).toBe(1);
      const trace = snapshot.control_trace;
      if (["unrelated_title", "duplicate_title", "backup_title", "malformed_title", "foreign_branch"].includes(scenario)) {
        expect(trace).toBeNull();
        expect(noEffectControlResult(trace, id)).toBeNull();
      } else if (scenario === "missing_attempt") {
        expect(readControlTrace(trace)).toBeNull();
        expect(noEffectControlResult(trace, id)).toBeNull();
      } else {
        expect(trace).toMatchObject({
          control_request_id: id, run_id: requestRunId, run_attempt: 1,
          url: root + requestRunId + "/attempts/1",
        });
        const expected = {
          plan_failed: ["INVENTORY_PLAN_FAILED", "inventory_plan", true],
          no_work: ["INVENTORY_NO_WORK", "inventory_plan", true],
          plan_failed_missing_persist: ["INVENTORY_PLAN_FAILED", "inventory_plan", false],
          worker_setup_failed: ["DELIVERY_CONTROL_SETUP_FAILED", "worker_setup", true],
          worker_failed: ["DELIVERY_CONTROL_FAILED", "worker_execution", false],
        }[scenario as string];
        if (scenario === "running") {
          expect(trace.status).toBe("queued");
          expect(noEffectControlResult(trace, id)).toBeNull();
        } else {
          if (!expected) throw new Error("Missing fixture expectation");
          expect(trace).toMatchObject({ code: expected[0], stage: expected[1], no_effect: expected[2] });
          expect(Boolean(noEffectControlResult(trace, id))).toBe(expected[2]);
          if (scenario === "plan_failed_missing_persist") {
            const observed = readControlTrace(trace);
            expect(observed).not.toBeNull();
            expect(controlTraceMessage(observed!)).toContain("later work started remains unverified");
          }
          expect(noEffectControlResult(trace, other)).toBeNull();
          expect(noEffectControlResult({ ...trace, url: "https://evil.example" }, id)).toBeNull();
        }
      }
      if (!isDelivery) expect(logs).toBe(0);
      if (scenario !== "running") expect(reads).toBe(1);
      else expect(reads).toBe(0);
    } finally {
      globalThis.fetch = previousFetch;
      Date.now = oldNow;
      keys.forEach((key, i) => {
        if (old[i] === undefined) delete process.env[key];
        else process.env[key] = old[i];
      });
    }
  });
}

for (const path of ["operations", "clients"] as const) {
  test(`browser ${path} clears only proven no-effect trace and keeps unverified state locked`, async ({ page }) => {
    test.skip(process.env.NEXT_PUBLIC_JOBSIFT_OPERATOR === "1", "Uses isolated fixture-mode APIs.");
    await page.setViewportSize({ width: 360, height: 850 });
    const key = "jobsift:unconfirmed-dispatch:v1:" + id;
    await page.addInitScript(([key]) => localStorage.setItem(key, "1"), [key]);
    let noEffect = false;
    let dispatches = 0;
    let reads = 0;
    await page.context().route("**/api/control/dispatch", route => {
      dispatches++;
      return route.abort();
    });
    await page.context().route("**/api/control/status*", route => {
      const request = new URL(route.request().url()).searchParams.get("control_request_id");
      if (request === id) reads++;
      return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({
        data: {
          control_ready: true,
          inventory: { name: "Inventory", state: "active", url: "https://example.invalid", runs: [] },
          delivery: { name: "Delivery", state: "active", url: "https://example.invalid", runs: [] },
          operator_snapshot: {
            complete: false, truncated: false, observed_at: null, run: null, profiles: [],
            state_error: "No authoritative state", confirmed_control_request_id: null, confirmed_run: null,
            control_trace: request !== id ? null : {
              control_request_id: id, run_id: 123, run_attempt: 2, run_number: 83,
              url: root + "123/attempts/2", status: "completed", conclusion: "failure",
              code: noEffect ? "INVENTORY_PLAN_FAILED" : "DELIVERY_CONTROL_FAILED",
              stage: noEffect ? "inventory_plan" : "worker_execution", no_effect: noEffect,
            },
          },
        },
      }) });
    });
    await page.goto("/" + path);
    const summary = path === "operations" ? "#manual-controls > summary" : ".client-extra-tools > summary";
    await page.locator(summary).click();
    const button = page.getByRole("button", { name: path === "operations" ? "Run inventory refresh" : "Find jobs now" });
    await expect.poll(() => reads).toBeGreaterThan(0);
    await expect(button).toBeDisabled();
    await expect(page.getByRole("link", { name: "Run #83 (attempt 2)" }).first()).toHaveAttribute("href", root + "123/attempts/2");
    expect(await page.evaluate(key => localStorage.getItem(key), key)).toBe("1");
    noEffect = true;
    await expect.poll(() => page.evaluate(key => localStorage.getItem(key), key), { timeout: 12000 }).toBeNull();
    await expect(button).toBeDisabled(); // No authoritative state: still no mutation permissions.
    expect(dispatches).toBe(0);
  });
}
