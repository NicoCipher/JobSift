import assert from "node:assert/strict";
import test from "node:test";
import { GOOGLE_OWNER_DRIVE_SCOPE, googleOwnerSetupAvailable, planGoogleOwnerSheet } from "../../lib/google-sheet-owner-access.ts";

const FILE = "synthetic_sheet", TITLE = "Jobs", ID = 12;
const MIME = "application/vnd.google-apps.spreadsheet";
const HEADERS = ["Job Title", "Company Name", "Job Link", "Job Description", "Job Platform",
  "Status", "Batch ID", "Batch Prepared At", "Job ID"];
const config = { enabled: true, origin: "https://owner.example.test",
  clientId: "synthetic.apps.googleusercontent.com", pickerApiKey: "synthetic_browser_key_only",
  projectNumber: "123456", serviceAccountEmail: "synthetic@project.iam.gserviceaccount.com" };

class Fixture {
  rows = [];
  marker = null;
  fileMarker = null;
  fileClaimLost = false;
  fileClaimConflict = false;
  fileClaimWrites = 0;
  permission = null;
  calls = [];
  writes = 0;
  forceDuplicate = false;
  lostAck = false;
  humanRace = false;
  nullMarker = false;
  markerConflict = false;
  appAuthorized = true;
  filterResponse = null;
  rangeResponse = null;
  otherPermissions = [];
  gridColumns = 26;
  valuesOverride = "normal";
  async respond(plan) {
    this.calls.push(plan);
    const url = new URL(plan.url);
    const path = url.pathname;
    assert.ok(["www.googleapis.com", "sheets.googleapis.com"].includes(url.hostname));
    assert.equal(url.protocol, "https:");
    if (path === `/drive/v3/files/${FILE}`) return { status: 200, data: {
      id: FILE, mimeType: MIME, trashed: false, isAppAuthorized: this.appAuthorized, capabilities: { canShare: true },
    }};
    if (path.endsWith("/permissions")) {
      if (plan.method === "GET") return { status: 200, data: { permissions: [...this.otherPermissions, ...(this.permission ? [this.permission] : [])] } };
      assert.deepEqual(plan.body, { type: "user", role: "writer", emailAddress: config.serviceAccountEmail });
      this.permission = { id: "fixture", ...plan.body };
      return { status: 200, data: this.permission };
    }
    if (path.endsWith("/values:batchGetByDataFilter")) {
      assert.equal(plan.body.valueRenderOption, "FORMULA");
      assert.deepEqual(plan.body.dataFilters, [{ gridRange: { sheetId: ID } }]);
      return { status: 200, data: { spreadsheetId: FILE, valueRanges: [
        { dataFilters: this.filterResponse ?? plan.body.dataFilters, valueRange: { majorDimension: "ROWS", ...(this.valuesOverride === "omitted" && this.rows.length === 0 ? {} : { values: ["normal", "omitted"].includes(this.valuesOverride) ? structuredClone(this.rows) : this.valuesOverride }), range: this.rangeResponse ?? "Jobs!A1:Z1000" } },
      ]}};
    }
    if (path.includes("/developerMetadata/")) {
      if (this.markerConflict) return { status: 200, data: {
        metadataId: Number(path.split("/").at(-1)), metadataKey: "foreign", visibility: "PROJECT",
        metadataValue: "v1", location: { locationType: "SHEET", sheetId: ID },
      }};
      const id = Number(path.split("/").at(-1));
      if (this.fileMarker?.metadataId === id) return { status: 200, data: this.fileMarker };
      return this.marker?.metadataId === id && !this.nullMarker ? { status: 200, data: this.marker } : { status: 404 };
    }
    if (path.endsWith(":batchUpdate")) {
      const [claim, append] = plan.body.requests;
      const marker = claim.createDeveloperMetadata.developerMetadata;
      if (marker.location.spreadsheet === true) {
        assert.equal(plan.body.requests.length, 1);
        if (this.fileMarker) return { status: 400 };
        this.fileMarker = { ...marker, location: { locationType: "SPREADSHEET", spreadsheet: true } };
        this.fileClaimWrites++;
        if (this.fileClaimLost) throw Error("fixture claim acknowledgment lost");
        if (this.fileClaimConflict) return { status: 200, data: { spreadsheetId: FILE, replies: [] } };
        return { status: 200, data: { spreadsheetId: FILE, replies: [{
          createDeveloperMetadata: { developerMetadata: this.fileMarker },
        }] } };
      }
      assert.equal(marker.visibility, "PROJECT");
      assert.equal(marker.location.sheetId, ID);
      assert.ok(marker.metadataId > 0);
      assert.equal(append.appendCells.sheetId, ID);
      assert.equal(append.appendCells.fields, "userEnteredValue");
      const header = append.appendCells.rows[0].values.map(c => c.userEnteredValue.stringValue);
      assert.deepEqual(header, HEADERS);
      if (this.forceDuplicate && !this.marker) {
        // Simulate simultaneous first request having committed immediately
        // before this one. Metadata ID collision rolls back *whole* second batch.
        this.marker = { ...marker, location: { locationType: "SHEET", sheetId: ID } };
        this.rows.push(header); this.writes++;
        return { status: 400 };
      }
      if (this.marker) return { status: 400 };
      this.marker = { ...marker, location: { locationType: "SHEET", sheetId: ID } };
      if (this.humanRace) this.rows.push(["human"]);
      this.rows.push(header); this.writes++;
      if (this.lostAck) throw Error("fixture acknowledgement lost");
      return { status: 200, data: { spreadsheetId: FILE, replies: [{}, {}] } };
    }
    assert.equal(path, `/v4/spreadsheets/${FILE}`);
    return { status: 200, data: { spreadsheetId: FILE, sheets: [
      { properties: { sheetId: ID, title: TITLE, sheetType: "GRID", gridProperties: { rowCount: 1000, columnCount: this.gridColumns } } },
    ]}};
  }
}
function connect(f, overrides = {}) {
  return planGoogleOwnerSheet({
    config, origin: config.origin, ownerConfirmed: true,
    pastedUrl: `https://docs.google.com/spreadsheets/d/${FILE}/edit#gid=${ID}`,
    selectedFile: { id: FILE, mimeType: MIME }, grantedScope: GOOGLE_OWNER_DRIVE_SCOPE,
    respond: f.respond.bind(f), ...overrides,
  });
}
const choice = { sheetId: ID, title: TITLE };
test("not configured, wrong file or scope do not issue any planned request", () => {
  const f = new Fixture();
  assert.equal(googleOwnerSetupAvailable(null, config.origin), false);
  assert.throws(() => connect(f, { config: null }), /GOOGLE_OWNER_SETUP_UNAVAILABLE/);
  assert.throws(() => connect(f, { grantedScope: "https://www.googleapis.com/auth/drive" }), /GOOGLE_OWNER_SETUP_UNAVAILABLE/);
  assert.throws(() => connect(f, { selectedFile: { id: "different", mimeType: MIME } }), /SELECTED_FILE_MISMATCH/);
  assert.deepEqual(f.calls, []);
});
test("empty sheet exactly one marker+header batch plus writer grant, retry no mutation", async () => {
  const f = new Fixture();
  const s = connect(f);
  assert.deepEqual(await s.worksheets(), [choice]);
  const result = await s.prepare(choice);
  assert.equal(result.bindingStatus, "awaiting_registered_runtime_admission");
  assert.deepEqual(f.rows, [HEADERS]);
  assert.equal(f.writes, 1);
  assert.equal(result.initialized, true);
  await connect(f).prepare(choice);
  assert.equal(f.writes, 1);
  assert.equal(f.calls.filter(c => c.method === "POST" && c.url.includes("/permissions?")).length, 1);
});
test("competing same marker batch fails atomically, reconciles without duplicate append", async () => {
  const f = new Fixture(); f.forceDuplicate = true;
  const result = await connect(f).prepare(choice);
  assert.equal(result.initialized, true);
  assert.deepEqual(f.rows, [HEADERS]);
  assert.equal(f.writes, 1);
  assert.equal(f.calls.filter(c => c.url.endsWith(":batchUpdate") && c.body.requests.length === 2).length, 1);
});
test("marker ID collision holds before grant or append", async () => {
  const f = new Fixture(); f.markerConflict = true;
  await assert.rejects(connect(f).prepare(choice), /HEADER_MARKER_CONFLICT/);
  assert.equal(f.permission, null);
  assert.equal(f.writes, 0);
});
test("lost ack exact marker and header reconciled; absent marker holds, never resend", async () => {
  const f = new Fixture(); f.lostAck = true;
  const result = await connect(f).prepare(choice);
  assert.equal(result.initialized, true);
  assert.equal(f.writes, 1);
  const unseen = new Fixture(); unseen.lostAck = true; unseen.nullMarker = true;
  await assert.rejects(connect(unseen).prepare(choice), /HEADER_INITIALIZATION_UNCONFIRMED/);
  assert.equal(unseen.writes, 1);
  assert.equal(unseen.calls.filter(c => c.url.endsWith(":batchUpdate") && c.body.requests.length === 2).length, 1);
});
test("human edit race does not overwrite and cannot report setup ready", async () => {
  const f = new Fixture(); f.humanRace = true;
  await assert.rejects(connect(f).prepare(choice), /WORKSHEET_CHANGED_DURING_SETUP/);
  assert.deepEqual(f.rows, [["human"], HEADERS]);
  await assert.rejects(connect(f).prepare(choice), /HEADER_MARKER_CONFLICT/);
  assert.equal(f.writes, 1);
});
test("existing mapped data preserved, reports count only, no init marker", async () => {
  const f = new Fixture(); f.rows = [["Role","Company","URL"], ["Engineer","A","https://example.test/private"]];
  const before = structuredClone(f.rows);
  const result = await connect(f).prepare(choice);
  assert.deepEqual(f.rows, before);
  assert.equal(f.writes, 0);
  assert.equal(result.existingLinkCells, 1);
  assert.equal(JSON.stringify(result).includes("https://example.test"), false);
});
test("wide-data formula and ambiguous headers held before sharing", async () => {
  for (const values of [[[...Array(10).fill(""), "=IF(TRUE,0,0)"]], [["Title","Role","Company","URL"]]]) {
    const f = new Fixture(); f.rows = values;
    await assert.rejects(connect(f).prepare(choice), /EXISTING_HEADERS_NEED_REVIEW/);
    assert.equal(f.permission, null);
    assert.equal(f.writes, 0);
  }
});

 test("Google exact file has not been authorized for app: permission and header writes held", async () => {
  const f = new Fixture(); f.appAuthorized = false;
  await assert.rejects(connect(f).prepare(choice), /OWNER_CANNOT_SHARE_SELECTED_FILE/);
  assert.equal(f.permission, null); assert.equal(f.writes, 0);
});

test("lost or malformed file claim acknowledgement never grants, repeat only reads", async () => {
  for (const mode of ["fileClaimLost", "fileClaimConflict"]) {
    const f = new Fixture(); f[mode] = true;
    await assert.rejects(connect(f).prepare(choice), /WRITER_SETUP_HELD/);
    await assert.rejects(connect(f).prepare(choice), /WRITER_SETUP_HELD/);
    assert.equal(f.fileClaimWrites, 1);
    assert.equal(f.permission, null);
    assert.equal(f.writes, 0);
  }
});
test("preexisting exact writer does not create file claim; only safe header init", async () => {
  const f = new Fixture();
  f.permission = { id: "fixture", type: "user", role: "writer", emailAddress: config.serviceAccountEmail };
  await connect(f).prepare(choice);
  assert.equal(f.fileClaimWrites, 0); assert.equal(f.writes, 1);
});

test("partial echoed row/column filter or other selector cannot authorize blank initialization", async () => {
  for (const filters of [
    [{ gridRange: { sheetId: ID, startRowIndex: 2, endRowIndex: 3 } }],
    [{ gridRange: { sheetId: ID, startColumnIndex: 2, endColumnIndex: 3 } }],
    [{ gridRange: { sheetId: ID }, a1Range: "Jobs!A2:B3" }],
  ]) {
    const f = new Fixture(); f.filterResponse = filters;
    await assert.rejects(connect(f).prepare(choice), /WORKSHEET_CONTENT_UNCONFIRMED/);
    assert.equal(f.permission, null); assert.equal(f.writes, 0); assert.equal(f.fileClaimWrites, 0);
  }
});
test("contradictory ValueRange A1 scope cannot authorize blank initialization", async () => {
  for (const range of ["Jobs!A3:A4", "Other!A1:Z1000", "Jobs!A1:B2", "Jobs!B1:Z1000"]) {
    const f = new Fixture(); f.rangeResponse = range;
    await assert.rejects(connect(f).prepare(choice), /WORKSHEET_CONTENT_UNCONFIRMED/);
    assert.equal(f.permission, null); assert.equal(f.writes, 0); assert.equal(f.fileClaimWrites, 0);
  }
});

test("nondeleted user permission with missing or malformed identity holds before claim", async () => {
  for (const permission of [{ id: "other", type: "user", role: "writer" },
    { id: "other", type: "user", emailAddress: "invalid", role: "reader" }]) {
    const f = new Fixture(); f.otherPermissions = [permission];
    await assert.rejects(connect(f).prepare(choice), /GOOGLE_PERMISSION_SCOPE_UNCONFIRMED/);
    assert.equal(f.permission, null); assert.equal(f.fileClaimWrites, 0); assert.equal(f.writes, 0);
  }
});
test("quoted full-sheet A1 range and full grid beyond Z remain usable", async () => {
  const f = new Fixture(); f.gridColumns = 27; f.rangeResponse = "'Jobs'!A1:AA1000";
  const result = await connect(f).prepare(choice);
  assert.equal(result.initialized, true);
});

test("explicit null or malformed present values are not proof of an empty sheet", async () => {
  for (const value of [null, {}, ""]) {
    const f = new Fixture(); f.valuesOverride = value;
    await assert.rejects(connect(f).prepare(choice), /WORKSHEET_CONTENT_UNCONFIRMED/);
    assert.equal(f.permission, null); assert.equal(f.fileClaimWrites, 0); assert.equal(f.writes, 0);
  }
});

test("omitted values or explicit empty array for a full grid remain legitimate blank", async () => {
  for (const representation of ["omitted", "normal"]) {
    const f = new Fixture(); f.valuesOverride = representation;
    const result = await connect(f).prepare(choice);
    assert.equal(result.initialized, true);
    assert.equal(f.writes, 1);
    assert.deepEqual(f.rows, [HEADERS]);
  }
});
