import assert from "node:assert/strict";
import { createHash, createHmac } from "node:crypto";
import { test } from "@playwright/test";
import { NextRequest } from "next/server";
import { POST } from "../app/api/onboarding/route";
import { OWNER_COOKIE, issueOwnerSession } from "../lib/owner-auth";
import { googleOwnerProofConfig, preparationHeaderSha256 } from "../lib/google-sheet-owner-server";
import { GOOGLE_DELIVERY_FIELDS, GOOGLE_DELIVERY_FIELDS_V2 } from "../lib/google-sheet-owner-access";

test("exact owner preparation witness binds only paused new registration, no dispatch", async () => {
  const original = globalThis.fetch;
  const origin = "https://synthetic.example.test";
  const rootKey = Buffer.alloc(32, 18);
  const vars = {
    JOBSIFT_OWNER_SESSION_SECRET: rootKey.toString("base64url"),
    JOBSIFT_OWNER_ACCESS_KEY_SHA256: "0".repeat(64),
    JOBSIFT_REQUIRE_OWNER_AUTH: "1",
    JOBSIFT_GOOGLE_OWNER_SETUP_ENABLED: "true",
    JOBSIFT_GOOGLE_SHEET_V2_ENABLED: "true",
    JOBSIFT_GOOGLE_OAUTH_CLIENT_ID: "synthetic.apps.googleusercontent.com",
    JOBSIFT_GOOGLE_PICKER_API_KEY: "synthetic_browser_key_only",
    JOBSIFT_GOOGLE_PROJECT_NUMBER: "123456",
    JOBSIFT_GOOGLE_OWNER_ORIGIN: origin,
    JOBSIFT_GOOGLE_DELIVERY_SERVICE_ACCOUNT_EMAIL: "synthetic@project.iam.gserviceaccount.com",
  };
  const old = Object.fromEntries(Object.keys(vars).map(key => [key, process.env[key]]));
  Object.assign(process.env, vars);
  let requests = 0;
  globalThis.fetch = async () => { requests++; throw new Error("no request authorized"); };
  const sha = (value: string) => createHash("sha256").update(value).digest("hex");
  const cookie = issueOwnerSession(rootKey);
  const config = googleOwnerProofConfig(process.env, origin);
  assert.ok(config);
  const headers = [...GOOGLE_DELIVERY_FIELDS];
  const headerSha = preparationHeaderSha256(headers);
  assert.ok(headerSha);
  const requestId = "01234567-89ab-4cde-8fab-0123456789ab";
  const sheetUrl = "https://docs.google.com/spreadsheets/d/synthetic-file/edit#gid=12";
  const baseProof = {
    v: 1, phase: "prepared", owner: sha(cookie), url: sheetUrl,
    pin: sha(JSON.stringify(config.public)), nonce: "1".repeat(48), expires: Date.now() + 60_000,
    clientName: "Synthetic client", registrationRequestId: requestId, sheetId: 12,
    tab: "Jobs", headerSha256: headerSha, existingRows: 0, existingLinkCells: 0,
  };
  function seal(proof: typeof baseProof & { headerVersion?: "v2" }) {
    const part = Buffer.from(JSON.stringify(proof)).toString("base64url");
    return part + "." + createHmac("sha256", config!.signingKey).update(part).digest("base64url");
  }
  const privateRequest = {
    request_id: requestId, operation: "create_client", profile_status: "paused", sheet_id: 12,
    header_sha256: headerSha,
    payload: {
      client_name: "Synthetic client", criteria: { role_titles: ["Software Engineer"], country: "US",
        work_modes: ["remote"], exclusions: [], preferred_terms: [], freshness_hours: 72 },
      daily_limit: 1, delivery_mode: "review", timezone: "Africa/Lagos",
      sheet: { url: sheetUrl, tab: "Jobs", column_mapping: Object.fromEntries(headers.map(x => [x, x])) },
    },
  };
  const body = { operation: "register_paused_client", preparation_witness: seal(baseProof), headers, payload: privateRequest };
  async function send(value: unknown, ownerCookie = cookie) {
    return POST(new NextRequest(origin + "/api/onboarding", {
      method: "POST", headers: { "Content-Type": "application/json", Origin: origin,
        Host: "synthetic.example.test", "Sec-Fetch-Site": "same-origin", Cookie: OWNER_COOKIE + "=" + ownerCookie },
      body: JSON.stringify(value),
    }));
  }
  try {
    const held = await send(body);
    assert.equal(held.status, 503);
    const response = await held.json();
    assert.equal(response.error.code, "PROVISIONING_ADMISSION_HELD");
    assert.equal(response.data.request_id, requestId);
    assert.equal(JSON.stringify(response).includes("Synthetic client"), false);
    assert.equal(JSON.stringify(response).includes(sheetUrl), false);
    const history = await send({ ...body, preparation_witness: seal({ ...baseProof, existingRows: 1, existingLinkCells: 1 }) });
    assert.equal(history.status, 409);
    assert.equal((await history.json()).error.code, "REGISTRATION_HISTORY_HELD");
    for (const changed of [
      { ...body, preparation_witness: body.preparation_witness + "x" },
      { ...body, preparation_witness: seal({ ...baseProof, expires: Date.now() - 1 }) },
      { ...body, headers: [...headers, "Extra"] },
      { ...body, payload: { ...privateRequest, request_id: "01234567-89ab-4cde-8fab-0123456789ac" } },
      { ...body, payload: { ...privateRequest, sheet_id: 13 } },
      { ...body, payload: { ...privateRequest, profile_status: "active" } },
      { ...body, payload: { ...privateRequest, payload: { ...privateRequest.payload, client_name: "Other" } } },
      { ...body, payload: { ...privateRequest, payload: { ...privateRequest.payload, delivery_mode: "auto" } } },
      { ...body, payload: { ...privateRequest, payload: { ...privateRequest.payload, sheet: { ...privateRequest.payload.sheet, tab: "Other" } } } },
      { ...body, payload: { ...privateRequest, payload: { ...privateRequest.payload, sheet: { ...privateRequest.payload.sheet, url: sheetUrl.replace("synthetic-file", "foreign-file") } } } },
      { ...body, payload: { ...privateRequest, payload: { ...privateRequest.payload, sheet: { ...privateRequest.payload.sheet, column_mapping: { ...privateRequest.payload.sheet.column_mapping, "Job Link": "Missing" } } } } },
    ]) {
      const mismatch = await send(changed);
      assert.equal(mismatch.status, 409);
      assert.equal((await mismatch.json()).error.code, "PREPARATION_WITNESS_HELD");
    }
    const v2Headers = [...GOOGLE_DELIVERY_FIELDS_V2];
    const v2Hash = preparationHeaderSha256(v2Headers)!;
    const v2Proof = { ...baseProof, headerSha256: v2Hash, headerVersion: "v2" as const };
    const v2Payload = {
      ...privateRequest, header_sha256: v2Hash,
      payload: { ...privateRequest.payload, sheet: { ...privateRequest.payload.sheet,
        column_mapping: Object.fromEntries(v2Headers.map(field => [field, field])) } },
    };
    const v2Body = { ...body, headers: v2Headers, preparation_witness: seal(v2Proof), payload: v2Payload };
    const v2Held = await send(v2Body);
    assert.equal(v2Held.status, 503);
    assert.equal((await v2Held.json()).error.code, "PROVISIONING_ADMISSION_HELD");
    for (const changed of [
      { ...v2Body, preparation_witness: seal({ ...baseProof, headerSha256: v2Hash }) },
      { ...body, preparation_witness: seal({ ...baseProof, headerVersion: "v2" }) },
      { ...v2Body, payload: { ...v2Payload, payload: { ...v2Payload.payload, sheet: {
        ...v2Payload.payload.sheet, column_mapping: privateRequest.payload.sheet.column_mapping,
      } } } },
      { ...v2Body, payload: { ...v2Payload, payload: { ...v2Payload.payload, sheet: {
        ...v2Payload.payload.sheet, column_mapping: { ...v2Payload.payload.sheet.column_mapping, "Delivered On": "Job ID" },
      } } } },
    ]) {
      const mismatch = await send(changed);
      assert.equal(mismatch.status, 409);
      assert.equal((await mismatch.json()).error.code, "PREPARATION_WITNESS_HELD");
    }
    assert.equal((await send(body, issueOwnerSession(rootKey))).status, 409);
    assert.equal((await send(body, "invalid-owner")).status, 401);
    assert.equal(requests, 0);
  } finally {
    globalThis.fetch = original;
    for (const [key, value] of Object.entries(old)) {
      if (value === undefined) delete process.env[key];
      else process.env[key] = value;
    }
  }
});
