import { test, expect } from "@playwright/test";
import {
  applicationLabel,
  decisionLabel,
  factText,
  metricText,
  safeExternalUrl,
} from "../lib/display";
import { FixtureJobSiftApi } from "../lib/api/fixture-api";
import { LiveJobSiftApi } from "../lib/api/live-api";
import { GET as proxyRead } from "../app/api/operator/[...path]/route";
import { GET as onboardingHealth } from "../app/api/onboarding/health/route";
import { GET as onboardingStatus, POST as onboardingLaunch } from "../app/api/onboarding/route";
import { NextRequest } from "next/server";
import { OWNER_COOKIE, issueOwnerSession } from "../lib/owner-auth";
import sodium from "libsodium-wrappers";
import { encryptProvisioningPayload } from "../lib/provisioning-crypto";
import type { ApiError } from "../lib/contracts/service";
import { canonicalTimeZone, validBatchId } from "../lib/control-validation";
const query = {
  client_id: "example-client",
  destination_id: "example-destination",
};

test("onboarding health preflight checks GitHub access without exposing secrets", async () => {
  const originalFetch = globalThis.fetch;
  const previousToken = process.env.JOBSIFT_GITHUB_TOKEN;
  const previousKey = process.env.JOBSIFT_PROVISIONING_KEY;
  process.env.JOBSIFT_GITHUB_TOKEN = "test-github-token";
  process.env.JOBSIFT_PROVISIONING_KEY = Buffer.alloc(32, 7).toString("base64url");

  globalThis.fetch = async (input) => {
    const url = String(input);
    if (url.endsWith("/actions/secrets/public-key")) {
      return Response.json({
        key: Buffer.alloc(32, 1).toString("base64"),
        key_id: "test-key",
      });
    }
    if (
      url.endsWith("/actions/workflows/operator-client-provision.yml") ||
      url.endsWith("/actions/workflows/operator-health-check.yml")
    ) {
      return Response.json({ state: "active" });
    }
    return Response.json({ name: url.split("/").pop(), updated_at: "2026-11-17T00:00:00Z" });
  };

  try {
    const request = new NextRequest("http://localhost:3000/api/onboarding/health");
    const response = await onboardingHealth(request);
    const body = await response.json();

    expect(response.status).toBe(200);
    expect(body.data.ready).toBe(true);
    expect(body.data.checks).toMatchObject({
      github_token: "configured",
      provisioning_key: "configured",
      actions_public_key: { status: "available", http_status: 200 },
      workflow: { status: "active", http_status: 200 },
      secret_write_permission: "not_verified",
      secret_value_match: "not_verifiable",
      database_connectivity: "not_checked",
      google_sheets_authentication: "not_checked",
    });
    expect(body.meta.trace_id).toMatch(
      /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i,
    );
    expect(JSON.stringify(body)).not.toContain("test-github-token");
    expect(JSON.stringify(body)).not.toContain(process.env.JOBSIFT_PROVISIONING_KEY);
  } finally {
    globalThis.fetch = originalFetch;
    if (previousToken === undefined) delete process.env.JOBSIFT_GITHUB_TOKEN;
    else process.env.JOBSIFT_GITHUB_TOKEN = previousToken;
    if (previousKey === undefined) delete process.env.JOBSIFT_PROVISIONING_KEY;
    else process.env.JOBSIFT_PROVISIONING_KEY = previousKey;
  }
});

test("control validation canonicalizes timezone aliases and rejects malformed IDs", () => {
  expect(canonicalTimeZone("america/new_york")).toBe("America/New_York");
  expect(canonicalTimeZone(" Africa/Lagos ")).toBe("Africa/Lagos");
  expect(canonicalTimeZone("\"; echo pwned; #")).toBeNull();
  expect(validBatchId("01234567-89ab-5cde-8fab-0123456789ab")).toBe(true);
  expect(validBatchId("\"; echo pwned; #")).toBe(false);
});

test("exact decision display labels", () => {
  expect(decisionLabel).toEqual({
    strong_match: "Strong match",
    possible_match: "Possible",
    needs_review: "Needs review",
    reject: "Rejected",
  });
});
test("unknown, absent, false and measured zero remain distinct", () => {
  expect(factText({ value: null, availability: "unknown" })).toBe("Unknown");
  expect(factText({ value: null, availability: "not_reported" })).toBe(
    "Not reported",
  );
  expect(factText({ value: false, availability: "reported" })).toBe("false");
  expect(
    metricText({
      value: 0,
      availability: "reported",
      unit: "exports",
      definition: "csv_rows_appended",
    }),
  ).toBe("0");
});
test("application labels and unsafe URL defense do not synthesize URLs", () => {
  expect(
    applicationLabel({
      application_url: "https://jobs.example.com/a",
      canonical_url: null,
      application_url_kind: "direct_apply",
    }),
  ).toBe("Open application");
  expect(
    applicationLabel({
      application_url: "https://jobs.example.com/a",
      canonical_url: null,
      application_url_kind: "vacancy_page",
    }),
  ).toBe("Open listing");
  expect(
    applicationLabel({
      application_url: null,
      canonical_url: null,
      application_url_kind: "unavailable",
    }),
  ).toBe("Application URL unavailable");
  expect(safeExternalUrl("javascript:alert(1)")).toBeNull();
  expect(safeExternalUrl("https://user:pass@example.com")).toBeNull();
});
test("fixture cursors retain values and reject mismatched scope", async () => {
  const api = new FixtureJobSiftApi();
  const first = await api.listJobs(query);
  expect(first.data).toHaveLength(40);
  const next = await api.listJobs({
    ...query,
    cursor: first.page.next_cursor!,
  });
  expect(next.data).toHaveLength(4);
  expect(next.page.snapshot_id).toBe(first.page.snapshot_id);
  const back = await api.listJobs({
    ...query,
    cursor: next.page.previous_cursor!,
  });
  expect(back.data).toEqual(first.data);
  await expect(
    api.listJobs({ ...query, q: "different", cursor: first.page.next_cursor! }),
  ).rejects.toMatchObject({ body: { error: { code: "INVALID_CURSOR" } } });
  await expect(
    api.getJob(
      "other-client",
      first.data[0].delivery_group_id,
      first.page.snapshot_id,
    ),
  ).rejects.toMatchObject({ status: 404 });
});
test("filtered query searches fixture transport; details preserve evidence", async () => {
  const api = new FixtureJobSiftApi();
  const result = await api.listJobs({
    ...query,
    q: " Alder ",
    source: ["greenhouse"],
  });
  expect(result.data.length).toBeGreaterThan(0);
  expect(
    result.data.every((row) =>
      row.representative_posting?.company.includes("Alder"),
    ),
  ).toBe(true);
  const detail = await api.getJob(
    query.client_id,
    result.data[0].delivery_group_id,
    result.page.snapshot_id,
  );
  expect(detail.data.members).toHaveLength(2);
  expect(detail.data.capabilities.can_edit_outcome).toEqual({
    allowed: false,
    reason: "not_implemented",
  });
});
test("correct evidence scope and dependency codes stay distinct", () => {
  const errors: ApiError["error"]["code"][] = [
    "EVIDENCE_SCOPE_UNAVAILABLE",
    "EVIDENCE_UNAVAILABLE",
  ];
  expect(new Set(errors).size).toBe(2);
});

test("history responses include the JOB-4 list envelope", async () => {
  const api = new FixtureJobSiftApi();
  const history = await api.getHistory(query.client_id);
  expect(history).toHaveProperty("page");
  expect(history).toMatchObject({
    page: { next_cursor: null, previous_cursor: null,
      known_total: { availability: "reported", value: 2, unit: "history_entries" } },
  });
});

test("job detail links retain the list evidence snapshot", async () => {
  const api = new FixtureJobSiftApi();
  const list = await api.listJobs(query);
  for (const job of list.data) {
    const url = new URL(job.detail_url, "https://example.invalid");
    expect(url.searchParams.get("snapshot_id")).toBe(list.page.snapshot_id);
  }
});

test("live adapter preserves the service snapshot and does not fabricate group evidence", async () => {
  const fixture = new FixtureJobSiftApi();
  const list = await fixture.listJobs(query);
  const group = await fixture.getJob(query.client_id, list.data[0].delivery_group_id, list.page.snapshot_id);
  const original = globalThis.fetch;
  const previousBase = process.env.JOBSIFT_SERVICE_URL;
  process.env.JOBSIFT_SERVICE_URL = "http://127.0.0.1:8000";
  const requested: string[] = [];
  globalThis.fetch = async (input) => {
    requested.push(String(input));
    return Response.json(requested.length === 1 ? list : {
      ...group,
      data: { ...group.data, provenance: { ...group.data.provenance, source_target: { source: "greenhouse" } } },
    });
  };
  try {
    const api = new LiveJobSiftApi();
    const result = await api.listJobs({ ...query, decision: ["strong_match"], source: ["greenhouse"] });
    expect(result.page.snapshot_id).toBe(list.page.snapshot_id);
    expect(result.data[0].delivery_group_id).toBe(list.data[0].delivery_group_id);
    const detail = await api.getJob(query.client_id, result.data[0].delivery_group_id, result.page.snapshot_id);
    expect(detail.data.provenance.source_target).toBe("source: greenhouse");
    expect(requested[0]).toContain("representation=groups");
    expect(requested[0]).toContain("decision=strong_match");
    expect(requested[1]).toContain(`snapshot_id=${list.page.snapshot_id}`);
  } finally {
    globalThis.fetch = original;
    if (previousBase === undefined) delete process.env.JOBSIFT_SERVICE_URL;
    else process.env.JOBSIFT_SERVICE_URL = previousBase;
  }
});

test("live adapter reads postings and snapshot detail independently of group representation", async () => {
  const original = globalThis.fetch;
  const previousBase = process.env.JOBSIFT_SERVICE_URL;
  process.env.JOBSIFT_SERVICE_URL = "http://127.0.0.1:8000";
  const posting = { posting_id: "job-1", title: "Support Engineer" };
  const envelope = { data: [posting], meta: { snapshot_id: "snapshot-1" }, page: { snapshot_id: "snapshot-1" } };
  const urls: string[] = [];
  globalThis.fetch = async input => {
    urls.push(String(input));
    return Response.json(urls.length === 1 ? envelope : { data: posting, meta: { snapshot_id: "snapshot-1" } });
  };
  try {
    const api = new LiveJobSiftApi();
    const list = await api.listPostings({ ...query, destination_id: "", q: "support" });
    expect(list.data[0].posting_id).toBe("job-1");
    await api.getPosting(query.client_id, "job-1", list.page.snapshot_id);
    expect(urls[0]).toContain("representation=postings");
    expect(urls[0]).not.toContain("destination_id=");
    expect(urls[1]).toContain("/jobs/postings/job-1?snapshot_id=snapshot-1");
  } finally {
    globalThis.fetch = original;
    if (previousBase === undefined) delete process.env.JOBSIFT_SERVICE_URL;
    else process.env.JOBSIFT_SERVICE_URL = previousBase;
  }
});

test("same-origin route forwards encoded opaque identifiers and blocks traversal", async () => {
  const original = globalThis.fetch;
  const previousBase = process.env.JOBSIFT_SERVICE_URL;
  process.env.JOBSIFT_SERVICE_URL = "http://127.0.0.1:8000";
  let forwarded = "";
  globalThis.fetch = async input => {
    forwarded = String(input);
    return Response.json({ data: { posting_id: "legacy.job 1" } });
  };
  const request = new NextRequest("http://127.0.0.1:3000/api/operator/clients/client.one/jobs/postings/legacy.job%201");
  try {
    const response = await proxyRead(request, { params: Promise.resolve({ path: ["clients", "client.one", "jobs", "postings", "legacy.job 1"] }) });
    expect(response.status).toBe(200);
    expect(forwarded).toContain("/clients/client.one/jobs/postings/legacy.job%201");
    const bad = await proxyRead(request, { params: Promise.resolve({ path: ["clients", "..", "jobs"] }) });
    expect(bad.status).toBe(400);
  } finally {
    globalThis.fetch = original;
    if (previousBase === undefined) delete process.env.JOBSIFT_SERVICE_URL;
    else process.env.JOBSIFT_SERVICE_URL = previousBase;
  }
});

test("history pagination and metadata describe the same client snapshot", async () => {
  const history = await new FixtureJobSiftApi().getHistory(query.client_id);
  expect(history.page.limit).toBe(40);
  expect(history.page.snapshot_id).toBe(history.meta.snapshot_id);
  expect(history.page.snapshot_id).toBeTruthy();
  expect(Date.parse(history.page.expires_at)).toBeGreaterThan(Date.now());
  expect(history.meta.scope).toEqual({ client_id: query.client_id,
    brief_revision_id: null, run_id: null, destination_id: null, cohort_id: null });
  expect(history.meta.source_failures).toEqual([]);
});


test("backend health preflight reports a missing worker key without fixing settings", async () => {
  const originalFetch = globalThis.fetch;
  const previousToken = process.env.JOBSIFT_GITHUB_TOKEN;
  const previousKey = process.env.JOBSIFT_PROVISIONING_KEY;
  process.env.JOBSIFT_GITHUB_TOKEN = "test-github-token";
  process.env.JOBSIFT_PROVISIONING_KEY = Buffer.alloc(32, 8).toString("base64url");

  globalThis.fetch = async (input, init) => {
    expect(init?.method).toBe("GET");
    const url = String(input);
    if (url.endsWith("/actions/secrets/public-key")) {
      return Response.json({
        key: Buffer.alloc(32, 2).toString("base64"),
        key_id: "test-key",
      });
    }
    if (
      url.endsWith("/actions/workflows/operator-client-provision.yml") ||
      url.endsWith("/actions/workflows/operator-health-check.yml")
    ) {
      return Response.json({ state: "active" });
    }
    if (url.endsWith("/actions/secrets/JOBSIFT_PROVISIONING_KEY")) {
      return new Response(null, { status: 404 });
    }
    return Response.json({ name: url.split("/").pop() });
  };

  try {
    const request = new NextRequest("http://localhost:3000/api/onboarding/health");
    const response = await onboardingHealth(request);
    const body = await response.json();

    expect(response.status).toBe(200);
    expect(body.data.ready).toBe(false);
    expect(body.data.summary).toContain("provisioning key");
    expect(body.data.checks.secret_value_match).toBe("not_verifiable");
    expect(body.data.checks.repository_secrets.JOBSIFT_PROVISIONING_KEY.status).toBe("missing");
  } finally {
    globalThis.fetch = originalFetch;
    if (previousToken === undefined) delete process.env.JOBSIFT_GITHUB_TOKEN;
    else process.env.JOBSIFT_GITHUB_TOKEN = previousToken;
    if (previousKey === undefined) delete process.env.JOBSIFT_PROVISIONING_KEY;
    else process.env.JOBSIFT_PROVISIONING_KEY = previousKey;
  }
});


test("onboarding launch failures include a trace ID and exact GitHub stage", async () => {
  const originalFetch = globalThis.fetch;
  const previousToken = process.env.JOBSIFT_GITHUB_TOKEN;
  const previousKey = process.env.JOBSIFT_PROVISIONING_KEY;
  const calls: string[] = [];
  process.env.JOBSIFT_GITHUB_TOKEN = "test-github-token";
  process.env.JOBSIFT_PROVISIONING_KEY = Buffer.alloc(32, 9).toString("base64url");
  globalThis.fetch = async (input) => {
    const url = String(input);
    calls.push(url);
    return new Response(JSON.stringify({ message: "forbidden" }), { status: 403 });
  };

  try {
    const request = new NextRequest("http://localhost:3000/api/onboarding", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Host: "localhost:3000",
        Origin: "http://localhost:3000",
        "sec-fetch-site": "same-origin",
      },
      body: JSON.stringify({ operation: "inspect_sheet", payload: {
        sheet_url: "https://docs.google.com/spreadsheets/d/test-sheet/edit",
        tab: "Jobs",
      } }),
    });
    const response = await onboardingLaunch(request);
    const body = await response.json();

    expect(response.status).toBe(503);
    expect(body.error).toMatchObject({
      code: "GITHUB_PUBLIC_KEY_REQUEST_FAILED",
      stage: "public_key_fetch",
      http_status: 403,
    });
    expect(body.data.state).toBe("failed");
    expect(body.data.operation).toBe("inspect_sheet");
    expect(body.data.control_request_id).toBe(body.meta.trace_id);
    expect(response.headers.get("X-JobSift-Trace-Id")).toBe(body.meta.trace_id);
    expect(calls).toHaveLength(1);
    expect(calls[0]).toContain("/actions/secrets/public-key");
  } finally {
    globalThis.fetch = originalFetch;
    if (previousToken === undefined) delete process.env.JOBSIFT_GITHUB_TOKEN;
    else process.env.JOBSIFT_GITHUB_TOKEN = previousToken;
    if (previousKey === undefined) delete process.env.JOBSIFT_PROVISIONING_KEY;
    else process.env.JOBSIFT_PROVISIONING_KEY = previousKey;
  }
});


test("signed health launch and terminal result never change GitHub settings", async () => {
  await sodium.ready;
  const originalFetch = globalThis.fetch;
  const previousToken = process.env.JOBSIFT_GITHUB_TOKEN;
  const previousKey = process.env.JOBSIFT_PROVISIONING_KEY;
  const authNames = ["JOBSIFT_REQUIRE_OWNER_AUTH", "JOBSIFT_OWNER_SESSION_SECRET",
    "JOBSIFT_OWNER_ACCESS_KEY_SHA256"] as const;
  const previousAuth = authNames.map((name) => process.env[name]);
  const ownerSecret = Buffer.alloc(32, 12);
  const cookie = OWNER_COOKIE + "=" + issueOwnerSession(ownerSecret);
  process.env.JOBSIFT_REQUIRE_OWNER_AUTH = "1";
  process.env.JOBSIFT_OWNER_SESSION_SECRET = ownerSecret.toString("base64url");
  process.env.JOBSIFT_OWNER_ACCESS_KEY_SHA256 = "a".repeat(64);
  let reference: { request_id: string; control_request_id: string } | null = null;
  const calls: Array<{ url: string; method: string; body?: string }> = [];
  const keyPair = sodium.crypto_box_keypair();
  const publicKey = sodium.to_base64(
    keyPair.publicKey,
    sodium.base64_variants.ORIGINAL,
  );
  process.env.JOBSIFT_GITHUB_TOKEN = "test-github-token";
  process.env.JOBSIFT_PROVISIONING_KEY = Buffer.alloc(32, 10).toString("base64url");

  globalThis.fetch = async (input, init) => {
    const url = String(input);
    const method = init?.method ?? "GET";
    calls.push({
      url,
      method,
      body: typeof init?.body === "string" ? init.body : undefined,
    });
    if (url.endsWith("/actions/secrets/public-key")) {
      return Response.json({ key: publicKey, key_id: "test-key" });
    }
    if (url.endsWith("/actions/secrets/JOBSIFT_PROVISIONING_KEY") && method === "PUT") {
      return new Response(null, { status: 201 });
    }
    if (url.endsWith("/actions/workflows/operator-health-check.yml/dispatches")) {
      return new Response(null, { status: 204 });
    }
    if (reference && url.endsWith("/actions/runs?event=workflow_dispatch&per_page=100")) {
      return Response.json({
        workflow_runs: [{
          id: 123, status: "completed", conclusion: "success",
          display_title: "JobSift backend health · " + reference.control_request_id,
        }],
      });
    }
    if (url.endsWith("/actions/runs/123/jobs?per_page=100")) {
      return Response.json({ jobs: [{ id: 456, name: "provision" }] });
    }
    if (reference && url.endsWith("/actions/jobs/456/logs")) {
      const ciphertext = encryptProvisioningPayload(
        process.env.JOBSIFT_PROVISIONING_KEY!,
        JSON.stringify({
          ...reference,
          operation: "health_check",
          result: { database_status: "connected", google_auth_status: "authenticated" },
        }),
      );
      return new Response("JOBSIFT_PROVISION_RESULT_CIPHERTEXT=" + ciphertext);
    }
    return new Response(null, { status: 404 });
  };

  try {
    const launch = (ownerCookie?: string) => onboardingLaunch(new NextRequest("http://localhost:3000/api/onboarding", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Host: "localhost:3000",
        Origin: "http://localhost:3000",
        "sec-fetch-site": "same-origin",
        ...(ownerCookie ? { Cookie: ownerCookie } : {}),
      },
      body: JSON.stringify({ operation: "health_check", payload: {} }),
    }));
    expect((await launch()).status).toBe(401);
    expect(calls).toHaveLength(0);
    const response = await launch(cookie);
    const body = await response.json();
    const dispatch = calls.find((call) => call.url.endsWith("/dispatches"));
    const dispatchBody = dispatch?.body ? JSON.parse(dispatch.body) : null;

    expect(response.status).toBe(202);
    expect(body.data).toMatchObject({
      state: "queued",
      operation: "health_check",
    });
    expect(body.data.control_request_id).toBe(body.meta.trace_id);
    expect(body.data.request_id).toMatch(
      /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i,
    );
    expect(dispatch?.url).toContain("/operator-health-check.yml/dispatches");
    expect(dispatchBody?.inputs).toMatchObject({
      operation: "health_check",
      request_id: body.data.request_id,
      control_request_id: body.data.control_request_id,
    });
    expect(dispatchBody?.inputs?.payload_ciphertext).not.toBe("{}");
    expect(calls.map((call) => call.method)).toEqual(["POST"]);

    reference = { request_id: body.data.request_id, control_request_id: body.data.control_request_id };
    const status = await onboardingStatus(new NextRequest(
      "http://localhost:3000/api/onboarding?control_request_id=" + reference.control_request_id,
      { headers: { Cookie: cookie } },
    ));
    expect(status.status).toBe(200);
    expect(status.headers.get("X-JobSift-Trace-Id")).toBe(reference.control_request_id);
    expect((await status.json()).data).toMatchObject({
      ...reference,
      workflow_run_id: 123,
      state: "ready",
      operation: "health_check",
      result: { database_status: "connected", google_auth_status: "authenticated" },
    });
    expect(calls.map((call) => call.method)).toEqual(["POST", "GET", "GET", "GET"]);
  } finally {
    globalThis.fetch = originalFetch;
    authNames.forEach((name, index) => {
      if (previousAuth[index] === undefined) delete process.env[name];
      else process.env[name] = previousAuth[index];
    });
    if (previousToken === undefined) delete process.env.JOBSIFT_GITHUB_TOKEN;
    else process.env.JOBSIFT_GITHUB_TOKEN = previousToken;
    if (previousKey === undefined) delete process.env.JOBSIFT_PROVISIONING_KEY;
    else process.env.JOBSIFT_PROVISIONING_KEY = previousKey;
  }
});


test("a completed operation remains successful if its later snapshot step fails", async () => {
  const originalFetch = globalThis.fetch;
  const previousToken = process.env.JOBSIFT_GITHUB_TOKEN;
  const previousKey = process.env.JOBSIFT_PROVISIONING_KEY;
  const controlRequestId = "66666666-6666-4666-8666-666666666666";
  const requestId = "77777777-7777-4777-8777-777777777777";
  const key = Buffer.alloc(32, 11).toString("base64url");
  process.env.JOBSIFT_GITHUB_TOKEN = "test-github-token";
  process.env.JOBSIFT_PROVISIONING_KEY = key;
  const ciphertext = encryptProvisioningPayload(
    key,
    JSON.stringify({
      request_id: requestId,
      control_request_id: controlRequestId,
      operation: "inspect_sheet",
      result: {
        tabs: ["Jobs"],
        selected_tab: "Jobs",
        headers: ["Role", "Company", "URL"],
        proposed_mapping: { "Job Title": "Role" },
        missing_required_fields: [],
      },
    }),
  );
  if (!ciphertext) throw new Error("test result encryption failed");

  globalThis.fetch = async (input) => {
    const url = String(input);
    if (url.endsWith("/actions/runs?event=workflow_dispatch&per_page=100")) {
      return Response.json({
        workflow_runs: [{
          id: 123,
          status: "completed",
          conclusion: "failure",
          display_title: "Provision operator client · " + controlRequestId,
          html_url: "https://github.com/NicoCipher/JobSift/actions/runs/123",
          run_number: 9,
          created_at: "2026-11-17T14:00:00Z",
          updated_at: "2026-11-17T14:01:00Z",
          completed_at: "2026-11-17T14:01:00Z",
        }],
      });
    }
    if (url.endsWith("/actions/runs/123/jobs?per_page=100")) {
      return Response.json({ jobs: [{ id: 456, name: "provision" }] });
    }
    if (url.endsWith("/actions/jobs/456/logs")) {
      return new Response(
        "JOBSIFT_PROVISION_RESULT_CIPHERTEXT=" + ciphertext + "\n",
        { status: 200 },
      );
    }
    return new Response(null, { status: 404 });
  };

  try {
    const request = new NextRequest(
      "http://localhost:3000/api/onboarding?control_request_id=" + controlRequestId,
    );
    const response = await onboardingStatus(request);
    const body = await response.json();

    expect(response.status).toBe(200);
    expect(body.data).toMatchObject({
      state: "ready",
      operation: "inspect_sheet",
      request_id: requestId,
      control_request_id: controlRequestId,
      workflow_conclusion: "failure",
      workflow_warning: "post_operation_workflow_step_failed",
      workflow_run_id: 123,
    });
    expect(body.data.result).toMatchObject({
      tabs: ["Jobs"],
      selected_tab: "Jobs",
      missing_required_fields: [],
    });
    expect(body.meta.trace_id).toBe(controlRequestId);
  } finally {
    globalThis.fetch = originalFetch;
    if (previousToken === undefined) delete process.env.JOBSIFT_GITHUB_TOKEN;
    else process.env.JOBSIFT_GITHUB_TOKEN = previousToken;
    if (previousKey === undefined) delete process.env.JOBSIFT_PROVISIONING_KEY;
    else process.env.JOBSIFT_PROVISIONING_KEY = previousKey;
  }
});

for (const evidence of [
  "job_missing", "logs_unavailable", "logs_empty", "worker_failure", "verified_result",
  "unrelated_run", "provisioning_timeout", "non_timeout_missing_logs",
]) {
  test("health workflow timeout keeps exact workflow and evidence state: " + evidence, async () => {
    const originalFetch = globalThis.fetch;
    const previousToken = process.env.JOBSIFT_GITHUB_TOKEN;
    const previousKey = process.env.JOBSIFT_PROVISIONING_KEY;
    const key = Buffer.alloc(32, 19).toString("base64url");
    process.env.JOBSIFT_GITHUB_TOKEN = "synthetic-test-token";
    process.env.JOBSIFT_PROVISIONING_KEY = key;
    const control = "11111111-1111-4111-8111-111111111111";
    const worker = "22222222-2222-4222-8222-222222222222";
    const titles = [
      { id: 55, display_title: "JobSift backend health · " + worker },
      { id: 123, display_title:
        (evidence === "provisioning_timeout" ? "Provision operator client · " : "JobSift backend health · ") + control },
    ];
    const marker = { control_request_id: control, request_id: worker, operation: "health_check" };
    const calls: string[] = [];

    globalThis.fetch = async (input, init) => {
      expect(init?.method ?? "GET").toBe("GET");
      const url = String(input);
      calls.push(url);
      if (url.endsWith("/actions/runs?event=workflow_dispatch&per_page=100")) {
        return Response.json({ workflow_runs: (evidence === "unrelated_run" ? titles.slice(0, 1) : titles).map(
          (title) => ({ ...title, status: "completed",
            conclusion: evidence === "non_timeout_missing_logs" ? "failure" : "timed_out" }),
        ) });
      }
      if (url.endsWith("/actions/runs/123/jobs?per_page=100")) {
        return Response.json({ jobs: ["job_missing", "provisioning_timeout"].includes(evidence) ? [] : [{ id: 456, name: "provision" }] });
      }
      if (!url.endsWith("/actions/jobs/456/logs")) throw new Error("Unexpected GitHub call");
      if (["logs_unavailable", "non_timeout_missing_logs"].includes(evidence)) {
        return new Response("private-response-not-for-the-owner", { status: 410 });
      }
      if (evidence === "worker_failure") {
        return new Response("JOBSIFT_PROVISION_ERROR=" + JSON.stringify({
          ...marker, code: "DATABASE_UNAVAILABLE",
          message: "The JobSift database connection could not be verified.",
        }));
      }
      if (evidence === "verified_result") {
        return new Response("JOBSIFT_PROVISION_RESULT_CIPHERTEXT=" + encryptProvisioningPayload(
          key, JSON.stringify({
            ...marker, result: { database_status: "connected", google_auth_status: "authenticated" },
          }),
        ));
      }
      return new Response("No diagnostic evidence was emitted.");
    };

    try {
      const response = await onboardingStatus(new NextRequest(
        "http://localhost:3000/api/onboarding?control_request_id=" + control,
      ));
      const body = await response.json();
      expect(response.headers.get("X-JobSift-Trace-Id")).toBe(control);
      expect(body.meta.trace_id).toBe(control);
      expect(JSON.stringify(body)).not.toContain("private-response-not-for-the-owner");
      if (evidence === "unrelated_run") {
        expect(response.status).toBe(200);
        expect(body.data).toMatchObject({ state: "queued", workflow_run_id: null });
        expect(calls).toHaveLength(1);
        return;
      }
      if (evidence === "provisioning_timeout" || evidence === "non_timeout_missing_logs") {
        expect(response.status).toBe(502);
        expect(body.data).toMatchObject({ state: "unknown", workflow_run_id: 123 });
        expect(body.error.stage).toBe(evidence === "provisioning_timeout" ? "job_lookup" : "workflow_logs");
        return;
      }
      expect(response.status).toBe(200);
      expect(body.data).toMatchObject({
        operation: "health_check", control_request_id: control, workflow_run_id: 123,
      });
      expect(calls).toHaveLength(evidence === "job_missing" ? 2 : 3);
      if (evidence === "verified_result") {
        expect(body.data).toMatchObject({
          state: "ready", request_id: worker, workflow_warning: "post_operation_workflow_step_failed",
        });
      } else if (evidence === "worker_failure") {
        expect(body.data).toMatchObject({
          state: "failed", request_id: worker, stage: "worker_execution", code: "DATABASE_UNAVAILABLE",
        });
      } else {
        expect(body.data).toMatchObject({
          state: "failed", request_id: null, stage: "workflow_timeout",
          code: "HEALTH_WORKFLOW_TIMED_OUT", conclusion: "timed_out",
        });
        expect(body.data.message).toContain("before health could be verified");
      }
    } finally {
      globalThis.fetch = originalFetch;
      if (previousToken === undefined) delete process.env.JOBSIFT_GITHUB_TOKEN;
      else process.env.JOBSIFT_GITHUB_TOKEN = previousToken;
      if (previousKey === undefined) delete process.env.JOBSIFT_PROVISIONING_KEY;
      else process.env.JOBSIFT_PROVISIONING_KEY = previousKey;
    }
  });
}

test("operator read bridge preserves request ID, retry advice and evidence tags", async () => {
  const original = globalThis.fetch;
  const previous = process.env.JOBSIFT_SERVICE_URL;
  process.env.JOBSIFT_SERVICE_URL = "http://127.0.0.1:8000";
  let requests = 0;
  const failure = {
    error: { code: "RATE_LIMITED", message: "Rate limited.", request_id: "exact-request",
      retryable: true, details: { recovery: "retry_later" } },
  };
  globalThis.fetch = async (_input, init) => {
    expect(init?.method).toBe("GET");
    requests++;
    return requests === 1 ? Response.json(failure, { status: 429, headers: {
      "X-Request-ID": "exact-request", "Retry-After": "30",
      "Set-Cookie": "internal=never-forward", "X-Debug": "private",
    } }) : Response.json({ data: { posting_id: "job-1" } }, { headers: {
      "X-Request-ID": "detail-request", "ETag": '"snapshot-evidence"',
    } });
  };
  const request = new NextRequest("http://127.0.0.1:3000/api/operator/clients/example-client/jobs/postings/job-1?snapshot_id=one");
  const context = { params: Promise.resolve({ path: ["clients", "example-client", "jobs", "postings", "job-1"] }) };
  try {
    const limited = await proxyRead(request, context);
    expect(limited.status).toBe(429);
    expect(await limited.json()).toEqual(failure);
    expect(limited.headers.get("X-Request-ID")).toBe("exact-request");
    expect(limited.headers.get("Retry-After")).toBe("30");
    expect(limited.headers.get("Cache-Control")).toBe("no-store");
    expect(limited.headers.get("Set-Cookie")).toBeNull();
    expect(limited.headers.get("X-Debug")).toBeNull();
    const detail = await proxyRead(request, context);
    expect(detail.status).toBe(200);
    expect(detail.headers.get("X-Request-ID")).toBe("detail-request");
    expect(detail.headers.get("ETag")).toBe('"snapshot-evidence"');
    expect(detail.headers.get("Cache-Control")).toBe("no-store");
    expect(requests).toBe(2);
  } finally {
    globalThis.fetch = original;
    if (previous === undefined) delete process.env.JOBSIFT_SERVICE_URL;
    else process.env.JOBSIFT_SERVICE_URL = previous;
  }
});

test("live reads retain typed recovery details rather than collapsing to message", async () => {
  const original = globalThis.fetch;
  const previous = process.env.JOBSIFT_SERVICE_URL;
  process.env.JOBSIFT_SERVICE_URL = "http://127.0.0.1:8000";
  try {
    for (const [code, status, recovery, retryable] of [
      ["SNAPSHOT_EXPIRED", 409, "refresh_snapshot", false],
      ["EVIDENCE_SCOPE_UNAVAILABLE", 409, "adjust_request", false],
      ["EVIDENCE_UNAVAILABLE", 503, "retry_later", true],
      ["RATE_LIMITED", 429, "retry_later", true],
    ] as const) {
      const body = { error: { code, message: "Public service message.", request_id: "service-request",
        retryable, details: { recovery } } };
      globalThis.fetch = async () => Response.json(body, { status,
        headers: status === 429 ? { "Retry-After": "30" } : {} });
      await expect(new LiveJobSiftApi().listJobs(query)).rejects.toMatchObject({
        message: body.error.message, status, body, retryAfter: status === 429 ? "30" : null,
      });
    }
  } finally {
    globalThis.fetch = original;
    if (previous === undefined) delete process.env.JOBSIFT_SERVICE_URL;
    else process.env.JOBSIFT_SERVICE_URL = previous;
  }
});

test("operator bridge local failures produce a correlated typed error without network details", async () => {
  const original = globalThis.fetch;
  const previous = process.env.JOBSIFT_SERVICE_URL;
  const request = new NextRequest("http://127.0.0.1:3000/api/operator/session");
  const context = { params: Promise.resolve({ path: ["session"] }) };
  try {
    delete process.env.JOBSIFT_SERVICE_URL;
    let calls = 0;
    globalThis.fetch = async () => { calls++; throw new Error("private upstream failure"); };
    for (const configured of [false, true]) {
      if (configured) process.env.JOBSIFT_SERVICE_URL = "http://127.0.0.1:8000";
      const unavailable = await proxyRead(request, context);
      expect(unavailable.status).toBe(503);
      const body = await unavailable.json();
      expect(body.error.request_id).toBeTruthy();
      expect(unavailable.headers.get("X-Request-ID")).toBe(body.error.request_id);
      expect(unavailable.headers.get("Cache-Control")).toBe("no-store");
      expect(body).toMatchObject({ error: { code: "EVIDENCE_UNAVAILABLE",
        retryable: true, details: { recovery: "retry_later" } } });
      expect(JSON.stringify(body)).not.toContain("private upstream failure");
    }
    expect(calls).toBe(1);
  } finally {
    globalThis.fetch = original;
    if (previous === undefined) delete process.env.JOBSIFT_SERVICE_URL;
    else process.env.JOBSIFT_SERVICE_URL = previous;
  }
});

test("live reads redact non-JSON proxy failures", async () => {
  const original = globalThis.fetch;
  const previous = process.env.JOBSIFT_SERVICE_URL;
  process.env.JOBSIFT_SERVICE_URL = "http://127.0.0.1:8000";
  globalThis.fetch = async () => new Response("private upstream HTML", { status: 502 });
  try {
    await expect(new LiveJobSiftApi().getSession()).rejects.toThrow("Could not load operator evidence.");
  } finally {
    globalThis.fetch = original;
    if (previous === undefined) delete process.env.JOBSIFT_SERVICE_URL;
    else process.env.JOBSIFT_SERVICE_URL = previous;
  }
});

test("live reads redact malformed JSON error text but keep known owner-auth recovery", async () => {
  const original = globalThis.fetch;
  const previous = process.env.JOBSIFT_SERVICE_URL;
  process.env.JOBSIFT_SERVICE_URL = "http://127.0.0.1:8000";
  try {
    for (const [status, code, message] of [
      [502, "UNKNOWN_INTERNAL_ERROR", "Could not load operator evidence."],
      [401, "OWNER_AUTH_REQUIRED", "Sign in as the owner to use JobSift."],
      [503, "OWNER_AUTH_NOT_CONFIGURED", "Owner authentication is not configured."],
      [502, "OWNER_AUTH_REQUIRED", "Could not load operator evidence."],
    ] as const) {
      globalThis.fetch = async () => Response.json({
        error: { code, message: "private upstream diagnostic" },
      }, { status });
      await expect(new LiveJobSiftApi().getSession()).rejects.toMatchObject({ message });
    }
  } finally {
    globalThis.fetch = original;
    if (previous === undefined) delete process.env.JOBSIFT_SERVICE_URL;
    else process.env.JOBSIFT_SERVICE_URL = previous;
  }
});

test("operator bridge passes null-body responses without inventing evidence", async () => {
  const original = globalThis.fetch;
  const previous = process.env.JOBSIFT_SERVICE_URL;
  process.env.JOBSIFT_SERVICE_URL = "http://127.0.0.1:8000";
  const request = new NextRequest("http://127.0.0.1:3000/api/operator/session");
  const context = { params: Promise.resolve({ path: ["session"] }) };
  try {
    for (const status of [204, 304]) {
      globalThis.fetch = async () => new Response(null, { status, headers: {
        "X-Request-ID": "test-empty", "ETag": '"empty-evidence"',
      } });
      const response = await proxyRead(request, context);
      expect(response.status).toBe(status);
      expect(response.headers.get("X-Request-ID")).toBe("test-empty");
      expect(response.headers.get("ETag")).toBe('"empty-evidence"');
      expect(response.body).toBeNull();
      expect(await response.text()).toBe("");
    }
  } finally {
    globalThis.fetch = original;
    if (previous === undefined) delete process.env.JOBSIFT_SERVICE_URL;
    else process.env.JOBSIFT_SERVICE_URL = previous;
  }
});

test("live reads reject unknown typed codes and unexpected recovery fields", async () => {
  const original = globalThis.fetch;
  const previous = process.env.JOBSIFT_SERVICE_URL;
  process.env.JOBSIFT_SERVICE_URL = "http://127.0.0.1:8000";
  try {
    const malformed = [
      { code: "UNKNOWN_INTERNAL_ERROR", details: {} },
      { code: "SNAPSHOT_EXPIRED", details: { recovery: "private debug text" } },
      { code: "SNAPSHOT_EXPIRED", details: { recovery: "refresh_snapshot", debug: "private" } },
    ];
    for (const item of malformed) {
      globalThis.fetch = async () => Response.json({ error: {
        ...item, message: "private diagnostic", request_id: "test",
        retryable: false,
      } }, { status: 409 });
      await expect(new LiveJobSiftApi().getSession()).rejects.toMatchObject({
        message: "Could not load operator evidence.",
      });
    }
    const validation = { error: { code: "VALIDATION_ERROR",
      message: "Invalid request.", request_id: "validation-1",
      retryable: false, details: { fields: [
        { path: "query", code: "invalid", message: "Invalid request." },
      ] } } };
    globalThis.fetch = async () => Response.json(validation, { status: 422 });
    await expect(new LiveJobSiftApi().listJobs(query)).rejects.toMatchObject({
      status: 422, body: validation,
    });
  } finally {
    globalThis.fetch = original;
    if (previous === undefined) delete process.env.JOBSIFT_SERVICE_URL;
    else process.env.JOBSIFT_SERVICE_URL = previous;
  }
});
