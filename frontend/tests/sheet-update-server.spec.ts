import assert from "node:assert/strict";
import { test } from "@playwright/test";
import { NextRequest } from "next/server";
import { POST, GET as receipt } from "../app/api/onboarding/route";
import { GET as status } from "../app/api/control/status/route";
import { issueOwnerSession, OWNER_COOKIE } from "../lib/owner-auth";
import { issueOperatorCapability } from "../lib/operator-capability";
import { encryptProvisioningPayload } from "../lib/provisioning-crypto";

const profile = "0123456789abcdef";
const binding = "a".repeat(64);
const requestId = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
const controlId = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb";
const privateSheet = "https://docs.google.com/spreadsheets/d/private-fixture/edit#gid=3";
const provisioning = Buffer.alloc(32, 7).toString("base64url");
const capabilityKey = Buffer.alloc(32, 9).toString("base64url");
const ownerKey = Buffer.alloc(32, 11);
const modes = { JOBSIFT_GITHUB_TOKEN: "fixture-token", JOBSIFT_PROVISIONING_KEY: provisioning,
  JOBSIFT_OWNER_SESSION_SECRET: ownerKey.toString("base64url"), JOBSIFT_OWNER_ACCESS_KEY_SHA256: "0".repeat(64),
  JOBSIFT_OPERATOR_CAPABILITY_SECRET: capabilityKey, JOBSIFT_REQUIRE_OWNER_AUTH: "1",
  JOBSIFT_OPERATOR_SHEET_UPDATE_ENABLED: "true", JOBSIFT_NEON_TRANSFER_GUARD: "true" };

async function isolated(run: () => Promise<void>) {
  const fetch = globalThis.fetch;
  const previous = Object.fromEntries(Object.keys(modes).map(k => [k, process.env[k]]));
  Object.assign(process.env, modes);
  globalThis.fetch = async () => { throw new Error("unexpected mock request"); };
  try { await run(); } finally {
    globalThis.fetch = fetch;
    for (const [key, value] of Object.entries(previous)) {
      if (value === undefined) delete process.env[key]; else process.env[key] = value;
    }
  }
}
function signedHeaders(signed = true, origin = "http://localhost:3000") {
  return { "Content-Type": "application/json", Host: "localhost:3000", Origin: origin,
    ...(signed ? { cookie: OWNER_COOKIE + "=" + issueOwnerSession(ownerKey) } : {}) };
}
function payload() {
  return { profile_id: profile, expected_binding_sha256: binding,
    profile_capability: issueOperatorCapability(capabilityKey, profile),
    sheet: { url: privateSheet, tab: "Jobs", column_mapping: { "Job Title": "Role", "Company Name": "Company", "Job Link": "URL" } } };
}
function launch(value: unknown, signed = true, origin?: string) {
  return POST(new NextRequest("http://localhost:3000/api/onboarding", { method: "POST", headers: signedHeaders(signed, origin),
    body: JSON.stringify({ operation: "update_sheet", payload: value }) }));
}

test("Sheet update default-off, owner and capability gates, no unadmitted dispatch", async () => isolated(async () => {
  let calls = 0;
  globalThis.fetch = async () => {
    calls++;
    throw Error("unexpected unadmitted request");
  };
  delete process.env.JOBSIFT_OPERATOR_SHEET_UPDATE_ENABLED;
  assert.equal((await launch(payload())).status, 503);
  process.env.JOBSIFT_OPERATOR_SHEET_UPDATE_ENABLED = "true";
  process.env.JOBSIFT_NEON_TRANSFER_GUARD = "false";
  assert.equal((await launch(payload())).status, 503);
  process.env.JOBSIFT_NEON_TRANSFER_GUARD = "true";
  assert.equal((await launch(payload(), false)).status, 401);
  assert.equal((await launch(payload(), true, "https://foreign.invalid")).status, 403);
  assert.equal((await launch({ ...payload(), profile_id: "f".repeat(16) })).status, 400);
  assert.equal((await launch({ ...payload(), expected_binding_sha256: "too-short" })).status, 400);
  assert.equal((await launch({ ...payload(), sheet: { ...payload().sheet, url: "https://foreign.invalid/secret" } })).status, 400);
  assert.equal(calls, 0);
  const response = await launch(payload());
  assert.equal(response.status, 503);
  assert.equal(response.headers.get("Cache-Control"), "no-store");
  assert.equal(calls, 0);
  const body = await response.json();
  assert.equal(body.error.code, "PROVISIONING_ADMISSION_HELD");
  const text = JSON.stringify(body);
  assert.ok(!text.includes(privateSheet) && !text.includes(binding));
}));

test("signed legacy provisioning operations hold before any credential sync or dispatch", async () => isolated(async () => {
  let calls = 0;
  globalThis.fetch = async () => { calls++; throw Error("unexpected request"); };
  const operations = {
    inspect_sheet: { sheet_url: privateSheet, tab: "Jobs" },
    health_check: {},
    create_client: {
      client_name: "Synthetic client", criteria: { role_titles: ["Software Engineer"], country: "US",
        work_modes: ["remote"], freshness_hours: 72 }, daily_limit: 10, delivery_mode: "review", timezone: "UTC",
      sheet: { url: privateSheet, tab: "Jobs", column_mapping: {} },
    },
  };
  // Prove the hold precedes reading the GitHub/provisioning key configuration.
  delete process.env.JOBSIFT_GITHUB_TOKEN;
  delete process.env.JOBSIFT_PROVISIONING_KEY;
  for (const [operation, value] of Object.entries(operations)) {
    const result = await POST(new NextRequest("http://localhost:3000/api/onboarding", {
      method: "POST", headers: signedHeaders(), body: JSON.stringify({ operation, payload: value }),
    }));
    assert.equal(result.status, 503);
    const body = await result.json();
    assert.equal(body.error.code, "PROVISIONING_ADMISSION_HELD");
    assert.equal(body.error.stage, "admission");
    assert.equal(body.data.operation, operation);
    assert.equal(body.data.state, "failed");
  }
  assert.equal(calls, 0);
}));

test("Sheet receipt uses signed exact request and main first attempt; malformed/foreign receipts held", async () => isolated(async () => {
  const result = { profile_id: profile, sheet_status: "ready", binding_sha256: binding, changed: true };
  let marker: Record<string, unknown> = { request_id: requestId, control_request_id: controlId, operation: "update_sheet", result };
  let run = { id: 12, display_title: "Provision operator client · " + controlId, status: "completed",
    conclusion: "success", head_branch: "main", event: "workflow_dispatch", run_attempt: 1 };
  let duplicate = false;
  let failed = false;
  let conflictTrace = false;
  let conflictSuccess = false;
  let duplicateMarker = false;
  let legacyError = false;
  let logReads = 0;
  globalThis.fetch = async input => {
    const url = String(input);
    if (url.endsWith("/actions/runs?event=workflow_dispatch&per_page=100")) return Response.json({ workflow_runs: duplicate ? [run, { ...run, id: 13 }] : [run] });
    if (url.endsWith("/actions/runs/12/jobs?per_page=100")) return Response.json({ jobs: [{ id: 14, name: "provision" }] });
    if (url.endsWith("/actions/jobs/14/logs")) {
      logReads++;
      if (failed) return new Response("JOBSIFT_PROVISION_ERROR=" + JSON.stringify({ operation: legacyError ? "create_client" : "update_sheet", request_id: legacyError ? controlId : requestId,
        control_request_id: controlId, code: "untrusted-fixture", message: privateSheet }) + (conflictTrace ?
        "\nJOBSIFT_OPERATION_TRACE=" + JSON.stringify({ operation: "create_client", request_id: controlId,
          control_request_id: controlId, failed_stage: "operation" }) : ""));
      const line = "JOBSIFT_PROVISION_RESULT_CIPHERTEXT=" + encryptProvisioningPayload(provisioning, JSON.stringify(marker));
      return new Response("2026-12-26T08:00:00.123456Z " + line + (duplicateMarker ? "\n" + line : "") +
        (conflictSuccess ? "\nJOBSIFT_OPERATION_TRACE=" + JSON.stringify({ operation: "create_client", request_id: controlId, control_request_id: controlId }) : ""));
    }
    throw new Error("unexpected mock route");
  };
  const read = (id = requestId) => receipt(new NextRequest("http://localhost:3000/api/onboarding?control_request_id=" + controlId + "&request_id=" + id,
    { headers: signedHeaders() }));
  const response = await read();
  assert.equal(response.status, 200);
  assert.deepEqual((await response.json()).data.result, result);
  assert.equal(response.headers.get("Cache-Control"), "no-store");
  const validMarker = marker;
  marker = { operation: "create_client", request_id: controlId, control_request_id: controlId,
    result: { client_name: "Fixture", destination_name: "Jobs", delivery_mode: "review", daily_limit: 1, sheet_status: "ready", brief_revision: 1 } };
  assert.notEqual((await (await read()).json()).data?.state, "ready");
  const legacy = await receipt(new NextRequest("http://localhost:3000/api/onboarding?control_request_id=" + controlId,
    { headers: signedHeaders() }));
  assert.equal((await legacy.json()).data.state, "ready");
  marker = validMarker;
  conflictSuccess = true;
  assert.notEqual((await (await read()).json()).data?.state, "ready");
  conflictSuccess = false;
  duplicateMarker = true;
  assert.notEqual((await (await read()).json()).data?.state, "ready");
  duplicateMarker = false;
  assert.equal((await read("")).status, 400);
  const doubled = await receipt(new NextRequest("http://localhost:3000/api/onboarding?control_request_id=" + controlId + "&request_id=" + requestId + "&request_id=" + controlId, { headers: signedHeaders() }));
  assert.equal(doubled.status, 400);
  assert.notEqual((await (await read(controlId)).json()).data?.state, "ready");
  const before = logReads;
  duplicate = true;
  assert.notEqual((await (await read()).json()).data?.state, "ready");
  duplicate = false; run = { ...run, head_branch: "foreign" };
  assert.notEqual((await (await read()).json()).data?.state, "ready");
  assert.equal(logReads, before);
  run = { ...run, head_branch: "main" }; marker = { ...marker, result: { ...result, sheet_status: "unknown" } };
  assert.notEqual((await (await read()).json()).data?.state, "ready");
  failed = true; run = { ...run, conclusion: "failure" };
  const failure = await (await read()).text();
  assert.ok(!failure.includes(privateSheet) && !failure.includes("untrusted-fixture"));
  assert.equal(JSON.parse(failure).data.code, "SHEET_UPDATE_UNCONFIRMED");
  conflictTrace = true;
  assert.notEqual((await (await read()).json()).data?.state, "failed");
  conflictTrace = false; legacyError = true;
  assert.notEqual((await (await read()).json()).data?.state, "failed");
}));

test("owner status emits binding only from matching encrypted snapshot when enabled", async () => isolated(async () => {
  let snapshotProfile = profile;
  let runId = 9155;
  globalThis.fetch = async (input) => {
    const url = String(input);
    if (url.includes("/runs?per_page=8")) return Response.json({ workflow_runs: url.includes("/refresh-live-inventory.yml/") ? [{
      id: runId, run_number: runId, event: "workflow_dispatch", status: "completed", conclusion: "success",
      created_at: "2026-12-23T10:00:00Z", updated_at: "2026-12-23T10:01:00Z" }] : [] });
    if (url.includes("/actions/workflows/")) return Response.json({ name: "Fixture", state: "active" });
    if (url.includes(`/actions/runs/${runId}/jobs?`)) return Response.json({ jobs: [{ id: runId, name: "operator-snapshot", status: "completed" }] });
    if (url.endsWith(`/actions/jobs/${runId}/logs`)) return new Response("JOBSIFT_OPERATOR_STATE=" + JSON.stringify({
      schema_version: "operator-state-v1", observed_at: "2026-12-23T10:01:00Z", truncated: false,
      profiles: [{ profile_id: profile, operator_managed: true, profile_status: "paused", sheet_status: "ready",
        sheet_binding_sha256: "b".repeat(64), sheet_ciphertext: encryptProvisioningPayload(provisioning, JSON.stringify({
          profile_id: snapshotProfile, sheet_url: privateSheet, binding_sha256: binding })) }],
    }));
    throw new Error("unexpected mock route");
  };
  const read = () => status(new NextRequest("http://localhost:3000/api/control/status", { headers: signedHeaders() }));
  for (const [enabled, observed, expected] of [["false", profile, undefined], ["true", profile, binding], ["true", "f".repeat(16), undefined]]) {
    runId++;
    process.env.JOBSIFT_OPERATOR_SHEET_UPDATE_ENABLED = String(enabled);
    snapshotProfile = String(observed);
    const response = await read();
    const text = await response.text();
    assert.equal(response.status, 200);
    assert.ok(!text.includes(privateSheet) && !text.includes("sheet_ciphertext") && !text.includes("b".repeat(64)));
    assert.equal(JSON.parse(text).data.operator_snapshot.profiles[0].sheet_binding_sha256, expected);
  }
}));
