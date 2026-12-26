import assert from "node:assert/strict";
import { test } from "@playwright/test";
import { chooseExactSpreadsheet, googlePickerFileId, DRIVE_FILE_SCOPE, readGooglePickerConfig, requestGoogleCode, SPREADSHEET_MIME,
  type GooglePickerConfig, type GooglePickerSdk } from "../lib/google-picker-client";

const config: GooglePickerConfig = { enabled: true, clientId: "fixture.apps.googleusercontent.com",
  pickerApiKey: "synthetic_fixture_browser_key", projectNumber: "1234567", origin: "https://fixture.invalid",
  serviceAccountEmail: "fixture@fixture-project.iam.gserviceaccount.com" };

function fakeSdk(response: unknown, pickerResponse: unknown) {
  const calls: Record<string, unknown[]> = {};
  const record = (name: string, ...args: unknown[]) => { calls[name] = args; };
  let callback: (result: unknown) => void = () => {};
  class View {
    constructor(value: string) { record("view", value); }
    setMimeTypes(value: string) { record("mime", value); return this; }
    setMode(value: string) { record("mode", value); return this; }
  }
  class Builder {
    addView(view: unknown) { record("addView", view); return this; }
    setOAuthToken(token: string) { record("token", token); return this; }
    setDeveloperKey(key: string) { record("key", key); return this; }
    setAppId(id: string) { record("app", id); return this; }
    setOrigin(value: string) { record("origin", value); return this; }
    setSelectableMimeTypes(value: string) { record("selectMime", value); return this; }
    setMaxItems(value: number) { record("max", value); return this; }
    setCallback(value: typeof callback) { callback = value; return this; }
    build() { return { setVisible(value: boolean) { if (value) callback(pickerResponse); else record("close"); }, dispose() { record("dispose"); } }; }
  }
  const sdk: GooglePickerSdk = { accounts: { oauth2: { initCodeClient(options) {
    record("codeOptions", options);
    return { requestCode() { record("requestCode"); options.callback(response); } };
  } } }, picker: { DocsView: View, DocsViewMode: { LIST: "list" }, ViewId: { SPREADSHEETS: "spreadsheets" },
    Action: { PICKED: "picked", CANCEL: "cancel", ERROR: "error" }, PickerBuilder: Builder } };
  return { sdk, calls };
}

test("only restricted exact-origin public configuration may enable Picker", () => {
  assert.deepEqual(readGooglePickerConfig(config, config.origin), config);
  for (const invalid of [null, { ...config, enabled: false }, { ...config, clientSecret: "canary" },
    { ...config, projectNumber: "nonnumber" }, { ...config, serviceAccountEmail: "unknown@example.invalid" }]) {
    assert.equal(readGooglePickerConfig(invalid, config.origin), null);
  }
  assert.equal(readGooglePickerConfig(config, "https://other.invalid"), null);
});

test("GIS popup requests one exact scope, no accumulated scopes, and refuses mismatched state", async () => {
  const { sdk, calls } = fakeSdk({ code: "synthetic-code", scope: DRIVE_FILE_SCOPE, state: "signed" }, null);
  const pending = requestGoogleCode(sdk, config, "signed");
  assert.deepEqual(calls.requestCode, []); // request occurs synchronously from gesture
  assert.equal(await pending, "synthetic-code");
  const opts = calls.codeOptions[0] as Record<string, unknown>;
  assert.equal(opts.scope, DRIVE_FILE_SCOPE);
  assert.equal(opts.include_granted_scopes, false);
  assert.equal(opts.ux_mode, "popup");
  for (const response of [{ code: "synthetic", state: "other" }, { code: "synthetic", scope: "https://www.googleapis.com/auth/drive" }, { error: "private problem" }]) {
    assert.equal(await requestGoogleCode(fakeSdk(response, null).sdk, config, "signed"), null);
  }
});

test("Picker closes after exact single spreadsheet selection and refuses all other content", async () => {
  const doc = { id: "fixture", mimeType: SPREADSHEET_MIME };
  const { sdk, calls } = fakeSdk(null, { action: "picked", docs: [doc] });
  assert.equal(await chooseExactSpreadsheet(sdk, config, "synthetic-ephemeral-token", "fixture"), "selected");
  assert.deepEqual(calls.max, [1]);
  assert.deepEqual(calls.selectMime, [SPREADSHEET_MIME]);
  assert.deepEqual(calls.origin, [config.origin]);
  assert.deepEqual(calls.dispose, []);
  for (const docs of [[{ ...doc, id: "other" }], [{ ...doc, mimeType: "text/plain" }], [doc, doc], []]) {
    assert.equal(await chooseExactSpreadsheet(fakeSdk(null, { action: "picked", docs }).sdk, config, "token", "fixture"), "wrong_file");
  }
  assert.equal(await chooseExactSpreadsheet(fakeSdk(null, { action: "cancel" }).sdk, config, "token", "fixture"), "cancelled");
});

test("Google authorization only accepts exact canonical spreadsheet URLs and consistent tab IDs", () => {
  assert.equal(googlePickerFileId("https://docs.google.com/spreadsheets/d/fixture/edit#gid=0"), "fixture");
  assert.equal(googlePickerFileId("https://docs.google.com/spreadsheets/d/fixture/edit?gid=0#gid=0"), "fixture");
  for (const url of ["https://drive.google.com/open?id=fixture", "https://docs.google.com/spreadsheets/d/fixture/edit?gid=1#gid=2", "https://docs.google.com/spreadsheets/d/fixture/edit#gid=-1", "https://docs.google.com/spreadsheets/d/fixture/evil", "https://docs.google.com.evil.invalid/spreadsheets/d/fixture/edit"]) assert.equal(googlePickerFileId(url), null);
});
