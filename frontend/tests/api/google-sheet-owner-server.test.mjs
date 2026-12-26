import assert from "node:assert/strict";
import test from "node:test";
import { registerHooks } from "node:module";
registerHooks({ resolve(specifier, context, nextResolve) {
  if (specifier === "./google-sheet-owner-access") return nextResolve(specifier + ".ts", context);
  return nextResolve(specifier, context);
}});
const { googleOwnerServerConfig, googleOwnerProofConfig, handleGoogleOwnerAction, verifyPreparationWitness, preparationHeaderSha256 } = await import("../../lib/google-sheet-owner-server.ts");
const { GOOGLE_OWNER_DRIVE_SCOPE } = await import("../../lib/google-sheet-owner-access.ts");
const ORIGIN = "https://owner.example.test", FILE = "synthetic_sheet";
const NOW = 1800000000000, COOKIE = "fixture-owner-cookie";
const SHEET_URL = `https://docs.google.com/spreadsheets/d/${FILE}/edit#gid=12`;
const env = {
  JOBSIFT_GOOGLE_OWNER_SETUP_ENABLED: "true", JOBSIFT_GOOGLE_OAUTH_CLIENT_ID: "synthetic.apps.googleusercontent.com",
  JOBSIFT_GOOGLE_PICKER_API_KEY: "synthetic_browser_key_only", JOBSIFT_GOOGLE_PROJECT_NUMBER: "123456",
  JOBSIFT_GOOGLE_OWNER_ORIGIN: ORIGIN, JOBSIFT_GOOGLE_DELIVERY_SERVICE_ACCOUNT_EMAIL: "synthetic@project.iam.gserviceaccount.com",
  JOBSIFT_GOOGLE_OAUTH_CLIENT_SECRET: "synthetic-private-secret", JOBSIFT_OWNER_SESSION_SECRET: Buffer.alloc(32, 5).toString("base64url"),
};
const config = googleOwnerServerConfig(env, ORIGIN);
assert.ok(config);
const calls = [];
function json(value, status = 200) { return Response.json(value, { status }); }
const fixtureFetch = async (url, init) => {
  calls.push({ url, init });
  assert.equal(init.redirect, "error");
  assert.equal(init.cache, "no-store");
  assert.equal(init.credentials, "omit");
  assert.equal(init.referrerPolicy, "no-referrer");
  if (url === "https://oauth2.googleapis.com/token") {
    assert.equal(init.method, "POST");
    assert.equal(init.body.get("code"), "fixture-code");
    assert.equal(init.body.get("redirect_uri"), ORIGIN);
    assert.equal(init.body.get("client_secret"), env.JOBSIFT_GOOGLE_OAUTH_CLIENT_SECRET);
    return json({ access_token: "fixture-user-token", refresh_token: "must-not-return", scope: GOOGLE_OWNER_DRIVE_SCOPE,
      token_type: "Bearer", expires_in: 3600 });
  }
  assert.equal(init.headers.Authorization, "Bearer fixture-user-token");
  assert.equal(new URL(url).search.includes("fixture-user-token"), false);
  if (url.startsWith(`https://www.googleapis.com/drive/v3/files/${FILE}?`)) {
    return json({ id: FILE, mimeType: "application/vnd.google-apps.spreadsheet", trashed: false,
      isAppAuthorized: true, capabilities: { canShare: true } });
  }
  assert.ok(url.startsWith(`https://sheets.googleapis.com/v4/spreadsheets/${FILE}?`));
  return json({ spreadsheetId: FILE, sheets: [
    { properties: { sheetId: 12, title: "Jobs", sheetType: "GRID", gridProperties: { rowCount: 1000, columnCount: 26 } } },
    { properties: { sheetId: 13, title: "Other", sheetType: "GRID", gridProperties: { rowCount: 1000, columnCount: 26 } } },
  ]});
};
const action = (value, overrides = {}) => handleGoogleOwnerAction({
  config, ownerCookie: COOKIE, value, fetcher: fixtureFetch, clock: () => NOW, ...overrides,
});
async function start() {
  return action({ action: "start", spreadsheet_url: SHEET_URL, consent: true });
}
async function exchange(state) {
  return action({ action: "exchange", state, code: "fixture-code" });
}
test("default off, no config, exact origin, no client secret returned in public config", async () => {
  assert.equal(googleOwnerServerConfig({}, ORIGIN), null);
  assert.equal(googleOwnerServerConfig(env, "https://other.example.test"), null);
  assert.equal(googleOwnerServerConfig({ ...env, JOBSIFT_GOOGLE_OWNER_SETUP_ENABLED: "false" }, ORIGIN), null);
  const result = await start();
  assert.equal(JSON.stringify(result).includes("synthetic-private-secret"), false);
  assert.equal(JSON.stringify(result).includes(COOKIE), false);
});
test("mock OAuth code exchange exact scope only, token receipt signed, no refresh token returned", async () => {
  calls.length = 0;
  const first = await start(), result = await exchange(first.state);
  assert.equal(result.access_token, "fixture-user-token");
  assert.equal(result.expires_at, NOW + 300000);
  assert.equal(JSON.stringify(result).includes("must-not-return"), false);
  assert.equal(calls.length, 1);
  const inspection = await action({ action: "inspect", picker_receipt: result.picker_receipt,
    access_token: result.access_token, selected_file_id: FILE });
  assert.deepEqual(inspection, { worksheets: [{ sheetId: 12, title: "Jobs" }] });
  assert.equal(calls.length, 3);
  assert.equal(calls.slice(1).every(c => c.init.method === "GET"), true);
});
test("tampered, cross-owner and expired state, token substitution and foreign file fail before requests", async () => {
  const first = await start();
  calls.length = 0;
  for (const [state, options] of [[first.state + "x", {}], [first.state, { ownerCookie: "other" }],
    [first.state, { clock: () => NOW + 300001 }]]) {
    await assert.rejects(action({ action: "exchange", state, code: "fixture-code" }, options), /GOOGLE_OWNER_PROOF_UNCONFIRMED/);
  }
  assert.equal(calls.length, 0);
  const result = await exchange(first.state);
  calls.length = 0;
  for (const [token, selected] of [["wrong-token", FILE], [result.access_token, "other_file"]]) {
    await assert.rejects(action({ action: "inspect", picker_receipt: result.picker_receipt, access_token: token,
      selected_file_id: selected }), /GOOGLE_OWNER_PROOF_UNCONFIRMED/);
  }
  assert.equal(calls.length, 0);
});
test("broad or missing Google-returned scope cannot issue Picker token receipt", async () => {
  const first = await start();
  for (const scope of ["https://www.googleapis.com/auth/drive", undefined]) {
    await assert.rejects(action({ action: "exchange", state: first.state, code: "fixture-code" },
      { fetcher: async () => json({ access_token: "fixture-token", scope, token_type: "Bearer", expires_in: 3600 }) }),
      /GOOGLE_CONSENT_UNCONFIRMED/);
  }
});

async function signedPrepare(version, existingV1 = false) {
  const versionEnv = { ...env, ...(version === "v2" ? { JOBSIFT_GOOGLE_SHEET_V2_ENABLED: "true" } : {}) };
  const versionConfig = googleOwnerServerConfig(versionEnv, ORIGIN);
  assert.ok(versionConfig);
  const opts = { config: versionConfig };
  const startInput = { action: "start", spreadsheet_url: SHEET_URL, consent: true,
    client_name: "Synthetic client", ...(version === "v2" ? { header_version: "v2" } : {}) };
  if (version === "v2") await assert.rejects(action(startInput), /GOOGLE_CONSENT_UNCONFIRMED/);
  const started = await action(startInput, opts);
  const auth = await action({ action: "exchange", state: started.state, code: "fixture-code" }, opts);
  const providerCalls = [], markers = new Map(), rows = existingV1 ? [[
    "Job Title", "Company Name", "Job Link", "Job Description", "Job Platform",
    "Status", "Batch ID", "Batch Prepared At", "Job ID",
  ]] : [], conditionalFormats = [];
  let writer = null;
  const google = async (url, init) => {
    providerCalls.push({ url, method: init.method });
    assert.equal(init.headers.Authorization, "Bearer fixture-user-token");
    const path = new globalThis.URL(url).pathname;
    const body = init.body ? JSON.parse(init.body) : null;
    if (path === `/drive/v3/files/${FILE}`) return json({
      id: FILE, mimeType: "application/vnd.google-apps.spreadsheet", trashed: false,
      isAppAuthorized: true, capabilities: { canShare: true },
    });
    if (path.endsWith("/permissions")) {
      if (init.method === "GET") return json({ permissions: writer ? [writer] : [] });
      assert.deepEqual(body, { type: "user", role: "writer", emailAddress: env.JOBSIFT_GOOGLE_DELIVERY_SERVICE_ACCOUNT_EMAIL });
      assert.equal(markers.size, 1); // file-level acknowledged claim precedes Drive mutation
      writer = { ...body, id: "fixture-writer" };
      return json(writer);
    }
    if (path.endsWith("/values:batchGetByDataFilter")) return json({ spreadsheetId: FILE, valueRanges: [{
      dataFilters: [{ gridRange: { sheetId: 12 } }],
      valueRange: { range: "Jobs!A1:Z1000", majorDimension: "ROWS", values: rows },
    }] });
    if (path.includes("/developerMetadata/")) {
      const id = Number(path.split("/").at(-1));
      return markers.has(id) ? json(markers.get(id)) : json({}, 404);
    }
    if (path.endsWith(":batchUpdate")) {
      const [mark, append, conditional] = body.requests;
      const value = mark.createDeveloperMetadata.developerMetadata;
      if (markers.has(value.metadataId)) return json({}, 400);
      const record = { ...value, location: { ...value.location,
        locationType: value.location.spreadsheet ? "SPREADSHEET" : "SHEET" } };
      markers.set(value.metadataId, record);
      if (append) {
        assert.equal(append.appendCells.fields, "userEnteredValue,userEnteredFormat");
        assert.equal(value.metadataValue, version === "v2" ? "v3" : "v2");
        assert.ok(append.appendCells.rows[0].values.every(v => v.userEnteredFormat.textFormat.bold === true));
        assert.equal(body.requests.length, version === "v2" ? 3 : 2);
        assert.equal(body.requests.some(r => r.updateSheetProperties), false);
        rows.push(append.appendCells.rows[0].values.map(v => v.userEnteredValue.stringValue));
        if (version === "v2") conditionalFormats.push(conditional.addConditionalFormatRule.rule);
      }
      return json({ spreadsheetId: FILE, replies: [{ createDeveloperMetadata: { developerMetadata: record } }] });
    }
    assert.equal(path, `/v4/spreadsheets/${FILE}`);
    return json({ spreadsheetId: FILE, sheets: [{ properties: { sheetId: 12, title: "Jobs", sheetType: "GRID", gridProperties: { rowCount: 1000, columnCount: 26 } },
      ...(version === "v2" ? { conditionalFormats } : {}) }] });
  };
  const input = { action: "prepare", picker_receipt: auth.picker_receipt, access_token: auth.access_token,
    selected_file_id: FILE, sheet_id: 12, tab: "Jobs" };
  const first = await action(input, { ...opts, fetcher: google });
  assert.equal(first.access, "writer_confirmed");
  assert.equal(first.bindingStatus, "awaiting_registered_runtime_admission");
  assert.equal(first.initialized, !existingV1);
  const witnessConfig = googleOwnerProofConfig({ ...versionEnv, JOBSIFT_GOOGLE_OAUTH_CLIENT_SECRET: undefined }, ORIGIN);
  assert.ok(witnessConfig); // verification never needs the OAuth secret
  const proof = verifyPreparationWitness(witnessConfig, first.preparation_witness, COOKIE, NOW);
  assert.equal(proof.clientName, "Synthetic client");
  assert.equal(proof.registrationRequestId, first.registration_request_id);
  assert.equal(proof.headerSha256, preparationHeaderSha256(first.headers));
  assert.equal(proof.sheetId, 12);
  assert.equal(proof.tab, "Jobs");
  assert.equal(proof.existingRows, 0);
  const actualV2 = version === "v2" && !existingV1;
  assert.equal(proof.headerVersion, actualV2 ? "v2" : undefined);
  assert.equal(first.headers.length, actualV2 ? 10 : 9);
  assert.equal(first.headers.at(-1), actualV2 ? "Delivered On" : "Job ID");
  assert.equal(conditionalFormats.length, actualV2 ? 1 : 0);
  assert.equal(Object.hasOwn(proof, "tokenHash"), false);
  assert.throws(() => verifyPreparationWitness(witnessConfig, first.preparation_witness + "x", COOKIE, NOW));
  assert.throws(() => verifyPreparationWitness(witnessConfig, first.preparation_witness, "other", NOW));
  assert.throws(() => verifyPreparationWitness(witnessConfig, first.preparation_witness, COOKIE, NOW + 300000));
  assert.equal(rows.length, 1);
  assert.equal(markers.size, existingV1 ? 1 : 2);
  // New independent server invocation from identical signed token receipt.
  const replay = await action(input, { ...opts, fetcher: google });
  assert.equal(replay.initialized, false);
  assert.equal(replay.registration_request_id, first.registration_request_id);
  assert.equal(rows.length, 1);
  assert.equal(providerCalls.filter(c => c.method === "POST" && c.url.endsWith(":batchUpdate")).length, existingV1 ? 1 : 2);
  assert.equal(providerCalls.filter(c => c.method === "POST" && c.url.includes("/permissions?")).length, 1);
  assert.equal(JSON.stringify(first).includes("fixture-user-token"), false);
}
test("signed server V1 prepare carries one claim and header batch, no repeat mutation", async () => signedPrepare("v1"));
test("signed server explicit V2 prepare binds ten-column witness and one conditional rule, no repeat", async () => signedPrepare("v2"));
test("enabled V2 capability still signs actual existing V1 as V1 without restyling", async () => signedPrepare("v2", true));
