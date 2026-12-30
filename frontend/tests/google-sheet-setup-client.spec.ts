import assert from "node:assert/strict";
import { test } from "@playwright/test";
import { exchangeGoogleSetup, findGoogleSetupTab, getGoogleSetupConfig, prepareGoogleSetup, startGoogleSetup } from "../lib/google-sheet-setup-client";
import type { GooglePickerConfig } from "../lib/google-picker-client";

const config: GooglePickerConfig = { enabled: true, clientId: "fixture.apps.googleusercontent.com", pickerApiKey: "synthetic_fixture_browser_key",
  projectNumber: "1234567", origin: "https://fixture.invalid", serviceAccountEmail: "fixture@fixture-project.iam.gserviceaccount.com" };
const url = "https://docs.google.com/spreadsheets/d/fixture/edit";
function fake(responses: unknown[]) {
  const calls: Array<Record<string, unknown>> = [];
  const fetcher: typeof fetch = async (input, options) => {
    assert.equal(input, "/api/onboarding/google");
    assert.equal(options?.credentials, "same-origin");
    assert.equal(options?.cache, "no-store");
    assert.equal(options?.redirect, "error");
    if (options?.method === "POST") {
      assert.equal(new Headers(options.headers).get("X-Requested-With"), "XMLHttpRequest");
      calls.push(JSON.parse(String(options.body)) as Record<string, unknown>);
    } else calls.push({ action: "GET" });
    return Response.json(responses.shift());
  };
  return { fetcher, calls };
}
const session = () => ({ access_token: "synthetic-ephemeral-token", picker_receipt: "synthetic-signed-receipt", expires_at: Date.now() + 60000 });
test("exact same-origin setup stages do not imply registered delivery", async () => {
  const s = session();
  const { fetcher, calls } = fake([{ available: true, config }, { state: "signed-state", config }, s,
    { worksheets: [{ sheetId: 0, title: "Jobs" }, { sheetId: 8, title: "Archive" }] },
    { access: "writer_confirmed", headers: ["Job Title"], existingRows: 0, existingLinkCells: 0, initialized: true, bindingStatus: "awaiting_registered_runtime_admission" }]);
  assert.deepEqual(await getGoogleSetupConfig(config.origin, fetcher), config);
  const signed = await startGoogleSetup(url, config, fetcher);
  const observed = await exchangeGoogleSetup(signed, "synthetic-code", fetcher);
  const sheetId = await findGoogleSetupTab(observed, "fixture", "Jobs", fetcher);
  assert.equal(sheetId, 0);
  assert.deepEqual(await prepareGoogleSetup(observed, "fixture", sheetId, "Jobs", fetcher), { initialized: true });
  assert.deepEqual(calls, [{ action: "GET" }, { action: "start", spreadsheet_url: url, consent: true },
    { action: "exchange", state: "signed-state", code: "synthetic-code" },
    { action: "inspect", access_token: s.access_token, picker_receipt: s.picker_receipt, selected_file_id: "fixture" },
    { action: "prepare", access_token: s.access_token, picker_receipt: s.picker_receipt, selected_file_id: "fixture", sheet_id: 0, tab: "Jobs" }]);
});
test("configuration mismatch, expired receipt and ambiguous/wrong tab hold before further operations", async () => {
  assert.equal(await getGoogleSetupConfig(config.origin, fake([{ available: false }]).fetcher), null);
  await assert.rejects(startGoogleSetup(url, config, fake([{ state: "signed", config: { ...config, projectNumber: "9" } }]).fetcher));
  await assert.rejects(exchangeGoogleSetup("state", "code", fake([{ ...session(), expires_at: Date.now() - 1 }]).fetcher));
  const expired = fake([]);
  await assert.rejects(findGoogleSetupTab({ ...session(), expires_at: 0 }, "fixture", "Jobs", expired.fetcher));
  assert.deepEqual(expired.calls, []);
  for (const worksheets of [[{ sheetId: 1, title: "Archive" }], [{ sheetId: 1, title: "Jobs" }, { sheetId: 2, title: "Jobs" }], [{ sheetId: 0, title: "Jobs" }, { sheetId: 0, title: "Archive" }]]) {
    await assert.rejects(findGoogleSetupTab(session(), "fixture", "Jobs", fake([{ worksheets }]).fetcher));
  }
  await assert.rejects(prepareGoogleSetup(session(), "fixture", 0, "Jobs", fake([{ access: "writer_confirmed", bindingStatus: "registered" }]).fetcher));
});

test("client-bound preparation receipt stays opaque in page memory, never authorizes registration", async () => {
  const s = session();
  const expiresAt = s.expires_at - 1000;
  const requestId = "01234567-89ab-4cde-8fab-0123456789ab";
  const { fetcher, calls } = fake([{ state: "signed-state", config }, {
    access: "writer_confirmed", headers: ["Job Title", "Company Name", "Job Link"],
    existingRows: 0, existingLinkCells: 0, initialized: true,
    bindingStatus: "awaiting_registered_runtime_admission",
    preparation_witness: "opaque-signed-receipt", preparation_expires_at: expiresAt,
    registration_request_id: requestId, header_sha256: "a".repeat(64),
  }]);
  await startGoogleSetup(url, config, fetcher, "Synthetic client");
  const result = await prepareGoogleSetup(s, "fixture", 0, "Jobs", fetcher);
  assert.deepEqual(result, { initialized: true, preparation: {
    witness: "opaque-signed-receipt", expiresAt, requestId, headerSha256: "a".repeat(64),
    headers: ["Job Title", "Company Name", "Job Link"],
  } });
  assert.deepEqual(calls[0], { action: "start", spreadsheet_url: url, consent: true, client_name: "Synthetic client" });
  assert.equal(calls.length, 2);
  assert.equal(JSON.stringify(result).includes(s.access_token), false);
});


test("automatic V2 request only follows explicit signed server capability, never a browser default", async () => {
  const v2Config = { ...config, headerVersion: "v2" as const };
  const enabled = fake([{ available: true, config: v2Config }, { state: "signed-v2", config: v2Config }]);
  const observed = await getGoogleSetupConfig(config.origin, enabled.fetcher);
  assert.deepEqual(observed, v2Config);
  await startGoogleSetup(url, observed!, enabled.fetcher, "Synthetic client");
  assert.deepEqual(enabled.calls[1], { action: "start", spreadsheet_url: url, consent: true,
    client_name: "Synthetic client", header_version: "v2" });
  await assert.rejects(startGoogleSetup(url, config, fake([{ state: "unexpected", config: v2Config }]).fetcher));
});
