import { expect, test } from "@playwright/test";
import { NextRequest } from "next/server";
import { POST as dispatchControl } from "../app/api/control/dispatch/route";
import { ControlDispatchUnconfirmed, sendWorkflowCommand } from "../lib/operator-response";
import { clearUnconfirmedDispatch, readUnconfirmedDispatch, UNCONFIRMED_DISPATCH_PREFIX } from "../lib/unconfirmed-control";

const REQUEST_ID = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;
const inventoryCommand = {
  command: "inventory-refresh", workday_targets: "1",
  workday_detail_concurrency: "4", yield_extra_budget: "0",
};

for (const outcome of ["lost_reply", "upstream_failure", "rejected", "accepted"] as const) {
  test(`dispatch route preserves the worker correlation for ${outcome}`, async () => {
    test.skip(process.env.NEXT_PUBLIC_JOBSIFT_OPERATOR === "1", "Runs with isolated route authorization.");
    const oldFetch = globalThis.fetch;
    const oldToken = process.env.JOBSIFT_GITHUB_TOKEN;
    process.env.JOBSIFT_GITHUB_TOKEN = "fixture-secret";
    let sentId: unknown;
    let calls = 0;
    globalThis.fetch = async (input, init) => {
      ++calls;
      expect(String(input)).toBe("https://api.github.com/repos/NicoCipher/JobSift/actions/workflows/refresh-live-inventory.yml/dispatches");
      expect(init?.method).toBe("POST");
      const body = JSON.parse(String(init?.body));
      sentId = body.inputs.control_request_id;
      expect(sentId).toMatch(REQUEST_ID);
      if (outcome !== "accepted") expect(sentId).toBe("11111111-1111-4111-8111-111111111111");
      if (outcome === "lost_reply") throw new DOMException("fixture-private-message", "TimeoutError");
      if (outcome === "upstream_failure") return new Response("fixture-private-message", { status: 502 });
      if (outcome === "rejected") return new Response("fixture-private-message", { status: 403 });
      return new Response(null, { status: 204 });
    };
    try {
      const response = await dispatchControl(new NextRequest("http://localhost:3000/api/control/dispatch", {
        method: "POST", headers: { host: "localhost:3000", origin: "http://localhost:3000", "Content-Type": "application/json" },
        body: JSON.stringify(outcome === "accepted" ? inventoryCommand : {
          ...inventoryCommand, control_request_id: "11111111-1111-4111-8111-111111111111",
        }),
      }));
      const body = await response.json();
      expect(calls).toBe(1);
      expect(response.headers.get("Cache-Control")).toBe("no-store");
      expect(response.headers.get("X-Request-ID")).toBe(sentId);
      expect(JSON.stringify(body)).not.toContain("fixture-secret");
      expect(JSON.stringify(body)).not.toContain("fixture-private-message");
      if (outcome === "accepted") {
        expect(response.status).toBe(202);
        expect(body.data).toMatchObject({ accepted: true, control_request_id: sentId });
      } else {
        expect(response.status).toBe(outcome === "lost_reply" ? 504 : 502);
        expect(body.error).toMatchObject({
          code: outcome === "rejected" ? "CONTROL_DISPATCH_FAILED" : "CONTROL_DISPATCH_UNCONFIRMED",
          stage: "workflow_dispatch",
          control_request_id: sentId,
          retryable: false,
        });
      }
    } finally {
      globalThis.fetch = oldFetch;
      if (oldToken === undefined) delete process.env.JOBSIFT_GITHUB_TOKEN;
      else process.env.JOBSIFT_GITHUB_TOKEN = oldToken;
    }
  });
}


test("dispatch route rejects malformed caller correlation before any upstream call", async () => {
  test.skip(process.env.NEXT_PUBLIC_JOBSIFT_OPERATOR === "1", "Runs with isolated route authorization.");
  const originalFetch = globalThis.fetch;
  const originalToken = process.env.JOBSIFT_GITHUB_TOKEN;
  process.env.JOBSIFT_GITHUB_TOKEN = "fixture-secret";
  let calls = 0;
  globalThis.fetch = async () => { calls++; throw new Error("must not dispatch"); };
  try {
    const response = await dispatchControl(new NextRequest("http://localhost:3000/api/control/dispatch", {
      method: "POST", headers: { host: "localhost:3000", origin: "http://localhost:3000", "Content-Type": "application/json" },
      body: JSON.stringify({ ...inventoryCommand, control_request_id: "not-a-uuid" }),
    }));
    expect(response.status).toBe(400);
    expect(calls).toBe(0);
  } finally {
    globalThis.fetch = originalFetch;
    if (originalToken === undefined) delete process.env.JOBSIFT_GITHUB_TOKEN;
    else process.env.JOBSIFT_GITHUB_TOKEN = originalToken;
  }
});

test("canonical read-only admission rejects before any worker request", async () => {
  test.skip(process.env.NEXT_PUBLIC_JOBSIFT_OPERATOR === "1", "Runs with isolated route authorization.");
  const oldFetch = globalThis.fetch;
  const oldPin = process.env.JOBSIFT_CANONICAL_PROFILE_DISPLAY_PIN;
  process.env.JOBSIFT_CANONICAL_PROFILE_DISPLAY_PIN = "fixture-display-only";
  let calls = 0;
  globalThis.fetch = async () => { calls++; throw new Error("must not dispatch"); };
  try {
    const response = await dispatchControl(new NextRequest("http://localhost:3000/api/control/dispatch", {
      method: "POST", headers: { host: "localhost:3000", origin: "http://localhost:3000", "Content-Type": "application/json" },
      body: JSON.stringify({ ...inventoryCommand, control_request_id: "11111111-1111-4111-8111-111111111111" }),
    }));
    expect(response.status).toBe(503);
    expect(await response.json()).toEqual({ error: { code: "CONTROL_ADMISSION_HELD",
      message: "Read-only canonical client display is active. Live controls stay locked." } });
    expect(calls).toBe(0);
  } finally {
    globalThis.fetch = oldFetch;
    if (oldPin === undefined) delete process.env.JOBSIFT_CANONICAL_PROFILE_DISPLAY_PIN;
    else process.env.JOBSIFT_CANONICAL_PROFILE_DISPLAY_PIN = oldPin;
  }
});

test("dispatch reader persists the original before POST and releases only explicit rejection", async () => {
  const originalFetch = globalThis.fetch;
  const windowDescriptor = Object.getOwnPropertyDescriptor(globalThis, "window");
  const items = new Map<string, string>();
  let storageBlocked = false;
  Object.defineProperty(globalThis, "window", { configurable: true, value: {
    localStorage: {
      get length() { return items.size; },
      key: (i: number) => [...items.keys()][i] ?? null,
      getItem: (key: string) => items.get(key) ?? null,
      setItem: (key: string, value: string) => {
        if (storageBlocked) throw new Error("storage blocked");
        items.set(key, value);
      },
      removeItem: (key: string) => items.delete(key),
    },
  } });
  let calls = 0;
  let sentId = "";
  const outcomes: Array<(id: string) => Response> = [
    () => { throw new Error("private connection detail"); },
    () => new Response("<html>upstream unavailable</html>", { status: 502 }),
    () => Response.json({ data: { accepted: false } }, { status: 202 }),
    () => Response.json({ error: { code: "CONTROL_DISPATCH_UNCONFIRMED", control_request_id: "not-a-uuid" } }, { status: 504 }),
    () => Response.json({ data: { accepted: true, control_request_id: "11111111-1111-4111-8111-111111111111" } }, { status: 202 }),
    () => new Response("<html>proxy denied</html>", { status: 403 }),
    () => new Response("<html>proxy limited</html>", { status: 429 }),
    () => Response.json({ error: { code: "FORBIDDEN" } }, { status: 429 }),
    () => Response.json({ error: { code: "CONTROL_DISPATCH_FAILED", stage: "workflow_dispatch",
      control_request_id: "11111111-1111-4111-8111-111111111111" } }, { status: 502 }),
    (id) => Response.json({ data: { accepted: true, control_request_id: id } }, { status: 200 }),
    () => new Response("<html>service unavailable</html>", { status: 503 }),
    () => Response.json({ error: { code: "UNKNOWN_SERVICE_FAILURE" } }, { status: 503 }),
    () => Response.json({ error: { code: "CONTROL_ADMISSION_HELD" } }, { status: 502 }),
    () => Response.json({ error: { code: "VALIDATION_ERROR", message: "Invalid request." } }, { status: 400 }),
    () => Response.json({ error: { code: "OWNER_AUTH_REQUIRED", message: "Sign in as the owner." } }, { status: 401 }),
    () => Response.json({ error: { code: "FORBIDDEN", message: "This client is not authorized." } }, { status: 403 }),
    () => Response.json({ error: { code: "OWNER_AUTH_NOT_CONFIGURED", message: "Owner authentication is not configured." } }, { status: 503 }),
    () => Response.json({ error: { code: "CONTROL_NOT_CONFIGURED", message: "Production controls are not configured." } }, { status: 503 }),
    () => Response.json({ error: { code: "CONTROL_ADMISSION_HELD", message: "Read-only canonical client display is active. Live controls stay locked." } }, { status: 503 }),
    (id) => Response.json({ error: { code: "CONTROL_DISPATCH_FAILED", message: "GitHub did not accept the JobSift command.",
      stage: "workflow_dispatch", control_request_id: id } }, { status: 502 }),
  ];
  globalThis.fetch = async (_input, init) => {
    const command = JSON.parse(String(init?.body));
    sentId = command.control_request_id;
    expect(sentId).toMatch(REQUEST_ID);
    expect(items.get(UNCONFIRMED_DISPATCH_PREFIX + sentId)).toBe("1");
    return outcomes[calls++](sentId);
  };
  try {
    for (let i = 0; i < 13; i++) {
      const error = await sendWorkflowCommand(inventoryCommand).catch((value) => value);
      expect(error).toBeInstanceOf(ControlDispatchUnconfirmed);
      expect(error.controlRequestId).toBe(sentId);
      expect(readUnconfirmedDispatch()).toBe(sentId);
      // Another attempt cannot be submitted while this exact request is held.
      const before = calls;
      await expect(sendWorkflowCommand(inventoryCommand)).rejects.toMatchObject({ controlRequestId: sentId });
      expect(calls).toBe(before);
      clearUnconfirmedDispatch(sentId); // independent synthetic test case
    }
    for (const message of [
      "Invalid request.", "Sign in as the owner.", "This client is not authorized.",
      "Owner authentication is not configured.", "Production controls are not configured.",
      "Read-only canonical client display is active. Live controls stay locked.", "GitHub did not accept",
    ]) {
      await expect(sendWorkflowCommand(inventoryCommand)).rejects.toThrow(message);
      expect(readUnconfirmedDispatch()).toBeNull();
    }
    storageBlocked = true;
    await expect(sendWorkflowCommand(inventoryCommand)).rejects.toThrow("No command was sent.");
    expect(calls).toBe(20);
  } finally {
    globalThis.fetch = originalFetch;
    if (windowDescriptor) Object.defineProperty(globalThis, "window", windowDescriptor);
    else Reflect.deleteProperty(globalThis, "window");
  }
});

for (const path of ["operations", "clients"] as const) {
  test(`${path} keeps an uncertain dispatch locked until the exact command is confirmed`, async ({ page }) => {
    test.skip(process.env.NEXT_PUBLIC_JOBSIFT_OPERATOR === "1", "Uses isolated fixture-mode APIs.");
    await page.setViewportSize({ width: 360, height: 850 });
    let requestedId = "";
    const otherId = "22222222-2222-4222-8222-222222222222";
    let commands = 0;
    let statusQueries = 0;
    let correlated = false;
    let confirmed = false;
    const run = { status: "completed", conclusion: "success", run_number: 2, url: "https://github.com/NicoCipher/JobSift/actions/runs/123" };
    await page.context().route("**/api/control/status*", (route) => {
      const queryId = new URL(route.request().url()).searchParams.get("control_request_id");
      if (queryId === requestedId) ++statusQueries;
      return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({
        data: {
          control_ready: true,
          inventory: { name: "Inventory", state: "active", url: "https://example.invalid", runs: [] },
          delivery: { name: "Delivery", state: "active", url: "https://example.invalid", runs: [] },
          operator_snapshot: {
            complete: true, truncated: false, observed_at: "2026-12-23T12:00:00Z",
            state_error: null, run: null, profiles: [], control_request_id: otherId,
            confirmed_control_request_id: (correlated || confirmed) && queryId === requestedId ? requestedId : otherId,
            confirmed_run: correlated && !confirmed ? { ...run, status: "in_progress", conclusion: null } : run,
          },
        },
      }) });
    });
    await page.context().route("**/api/control/dispatch", async (route) => {
      ++commands;
      requestedId = route.request().postDataJSON().control_request_id;
      expect(requestedId).toMatch(REQUEST_ID);
      expect(await page.evaluate(id => localStorage.getItem("jobsift:unconfirmed-dispatch:v1:" + id), requestedId)).toBe("1");
      // Simulate the API response being entirely lost after the dispatch was
      // captured. The pre-saved caller UUID must remain discoverable.
      if (path === "clients") return route.abort("connectionreset");
      return route.fulfill({ status: 504, contentType: "application/json", body: JSON.stringify({
        error: { code: "CONTROL_DISPATCH_UNCONFIRMED", message: "JobSift could not confirm whether the command was accepted. Check status before trying again.",
          control_request_id: requestedId, stage: "workflow_dispatch", retryable: false },
      }) });
    });
    await page.goto("/" + path);
    const summary = path === "operations" ? "#manual-controls > summary" : ".client-extra-tools > summary";
    await page.locator(summary).click();
    const button = page.getByRole("button", { name: path === "operations" ? "Run inventory refresh" : "Find jobs now" });
    await expect(button).toBeEnabled();
    await button.click();
    await expect(page.locator(".operator-notice[data-tone=warning]")).toContainText("could not confirm");
    await expect(button).toBeDisabled();
    await expect.poll(() => statusQueries).toBeGreaterThan(0);
    await expect(button).toBeDisabled(); // unrelated completion doesn't reopen the controls
    expect(commands).toBe(1);
    correlated = true;
    const pollsBeforeCorrelation = statusQueries;
    // An exact ID without a terminal worker result is still unconfirmed.
    await expect.poll(() => statusQueries, { timeout: 12000 }).toBeGreaterThan(pollsBeforeCorrelation + 1);
    await expect(button).toBeDisabled();
    // The hold must survive reopening the page and another tab using the same
    // private operator account. No payload or secret is saved with the UUID.
    await page.reload();
    await page.locator(summary).click();
    await expect(button).toBeDisabled();
    const peer = await page.context().newPage();
    await peer.goto("/" + path);
    await peer.locator(summary).click();
    const peerButton = peer.getByRole("button", { name: path === "operations" ? "Run inventory refresh" : "Find jobs now" });
    await expect(peerButton).toBeDisabled();
    expect(await page.evaluate(id => localStorage.getItem("jobsift:unconfirmed-dispatch:v1:" + id), requestedId)).toBe("1");
    confirmed = true;
    await expect(button).toBeEnabled({ timeout: 15000 });
    await expect(peerButton).toBeEnabled({ timeout: 15000 });
    expect(await page.evaluate(id => localStorage.getItem("jobsift:unconfirmed-dispatch:v1:" + id), requestedId)).toBeNull();
    expect(commands).toBe(1); // poll-only recovery; never auto-repeat a mutation
  });
}
