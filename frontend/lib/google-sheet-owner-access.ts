/**
 * Owner-Google-only onboarding helper. Not a production binding authority.
 * Configuration would come from the signed, same-origin operator server. This
 * pure planner never handles OAuth tokens or makes network requests.
 * Production mutations remain on existing guarded server routes.
 */
export const GOOGLE_OWNER_DRIVE_SCOPE = "https://www.googleapis.com/auth/drive.file";
const MIME = "application/vnd.google-apps.spreadsheet";
const FILE_MARKER_KEY = "jobsift.writer.setup.claim.v1";
const MARKER_KEY = "jobsift.header.initialized.v1";
const MAX_RESPONSE = 2 * 1024 * 1024;
const SERVICE_EMAIL = /^[A-Za-z0-9][A-Za-z0-9._+-]{0,199}@[A-Za-z0-9.-]+\.gserviceaccount\.com$/;

// Exact existing Python DELIVERY_FIELDS / CSV_COLUMNS, no new schema.
export const GOOGLE_DELIVERY_FIELDS = Object.freeze([
  "Job Title", "Company Name", "Job Link", "Job Description", "Job Platform",
  "Status", "Batch ID", "Batch Prepared At", "Job ID",
]);
export const GOOGLE_DELIVERY_FIELDS_V2 = Object.freeze([...GOOGLE_DELIVERY_FIELDS, "Delivered On"]);
type HeaderVersion = "v1" | "v2";
type HeaderMarker = "v1" | "v2" | "v3";
const sameHeaders = (left: readonly unknown[], right: readonly unknown[]) =>
  left.length === right.length && left.every((value, index) => value === right[index]);
export function exactV2DeliveryLayout(headers: unknown, mapping?: Record<string, unknown>): boolean {
  return Array.isArray(headers) && sameHeaders(headers, GOOGLE_DELIVERY_FIELDS_V2) &&
    (mapping === undefined || (Object.keys(mapping).length === GOOGLE_DELIVERY_FIELDS_V2.length &&
      GOOGLE_DELIVERY_FIELDS_V2.every(field => Object.hasOwn(mapping, field) && mapping[field] === field)));
}
export function hasDeliveredOnHeader(headers: readonly unknown[]): boolean {
  return headers.some(header => typeof header === "string" &&
    header.toLowerCase().replace(/[^a-z0-9]+/g, " ").trim() === "delivered on");
}
const DAY_TRANSITION = '=IFERROR(AND(REGEXMATCH(TO_TEXT($J2),"^[0-9]{4}-[0-9]{2}-[0-9]{2}$"),$J2<>$J1),FALSE)';
const DAY_COLOR = Object.freeze({ red: 0.88, green: 0.96, blue: 0.91 });
function dayRule(sheetId: number) {
  return {
    ranges: [{ sheetId, startRowIndex: 1, endColumnIndex: 10 }],
    booleanRule: {
      condition: { type: "CUSTOM_FORMULA", values: [{ userEnteredValue: DAY_TRANSITION }] },
      format: { backgroundColorStyle: { rgbColor: DAY_COLOR }, textFormat: { bold: true } },
    },
  };
}
function exactDayRule(rules: unknown[], sheetId: number): boolean {
  if (rules.length !== 1) return false;
  const canonical = (value: unknown): unknown => Array.isArray(value) ? value.map(canonical) :
    value && typeof value === "object" ? Object.fromEntries(Object.entries(value)
      .sort(([a], [b]) => a < b ? -1 : a > b ? 1 : 0).map(([key, item]) => [key, canonical(item)])) : value;
  const rule = rules[0];
  if (!rule || typeof rule !== "object") return false;
  const value = structuredClone(rule) as ObjectValue;
  // GridRange can echo zero as explicit or omit the default start column.
  if (Array.isArray(value.ranges) && value.ranges.length === 1 &&
      value.ranges[0] && typeof value.ranges[0] === "object" &&
      value.ranges[0].startColumnIndex === 0) delete value.ranges[0].startColumnIndex;
  return JSON.stringify(canonical(value)) === JSON.stringify(canonical(dayRule(sheetId)));
}

type ObjectValue = Record<string, unknown>;
export type GoogleOwnerConfig = Readonly<{
  enabled: true; clientId: string; pickerApiKey: string; projectNumber: string;
  origin: string; serviceAccountEmail: string; headerVersion?: "v2";
}>;
export type WorksheetChoice = Readonly<{ sheetId: number; title: string }>;
type WorksheetGrid = WorksheetChoice & { rowCount: number; columnCount: number; conditionalFormats: unknown[] };
export type OwnerGooglePlan = {
  worksheets(): Promise<WorksheetChoice[]>;
  prepare(choice: WorksheetChoice): Promise<{
    access: "writer_confirmed"; headers: string[]; existingRows: number; existingLinkCells: number;
    initialized: boolean; bindingStatus: "awaiting_registered_runtime_admission"; headerVersion?: "v2";
  }>;
  close(): void;
};

export class GoogleSetupHeld extends Error {
  readonly code: string;
  constructor(code: string) { super(code); this.code = code; }
}
function hold(code: string): never { throw new GoogleSetupHeld(code); }
function record(value: unknown): ObjectValue {
  if (!value || typeof value !== "object" || Array.isArray(value)) hold("GOOGLE_RESPONSE_UNCONFIRMED");
  return value as ObjectValue;
}
function integer(value: unknown): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 0 && value <= 2147483647;
}
function text(value: unknown): value is string { return typeof value === "string"; }

export function googleOwnerSetupAvailable(config: unknown, origin: string): config is GoogleOwnerConfig {
  if (!config || typeof config !== "object") return false;
  const c = config as Partial<GoogleOwnerConfig>;
  try {
    return c.enabled === true && (!Object.hasOwn(c, "headerVersion") || c.headerVersion === "v2") && c.origin === origin && new URL(origin).origin === origin &&
      new URL(origin).protocol === "https:" &&
      typeof c.clientId === "string" && /^[A-Za-z0-9.-]+\.apps\.googleusercontent\.com$/.test(c.clientId) &&
      typeof c.pickerApiKey === "string" && /^[A-Za-z0-9_-]{20,128}$/.test(c.pickerApiKey) &&
      typeof c.projectNumber === "string" && /^[1-9][0-9]{2,20}$/.test(c.projectNumber) &&
      typeof c.serviceAccountEmail === "string" && SERVICE_EMAIL.test(c.serviceAccountEmail);
  } catch { return false; }
}
export function parseSheetUrl(value: string) {
  try {
    const url = new URL(value);
    const match = /^\/spreadsheets\/d\/([A-Za-z0-9][A-Za-z0-9._-]{0,127})\/(?:edit|view)?$/.exec(url.pathname);
    if (url.origin !== "https://docs.google.com" || url.username || url.password || !match) {
      hold("INVALID_SHEET_URL");
    }
    const gids = [...url.searchParams.getAll("gid"), ...new URLSearchParams(url.hash.slice(1)).getAll("gid")];
    if (gids.some(gid => !/^(0|[1-9][0-9]{0,9})$/.test(gid) || !integer(Number(gid))) ||
        new Set(gids).size > 1) hold("WORKSHEET_SCOPE_UNCONFIRMED");
    return { fileId: match[1], gid: gids.length ? Number(gids[0]) : null };
  } catch (error) {
    if (error instanceof GoogleSetupHeld) throw error;
    hold("INVALID_SHEET_URL");
  }
}

/**
 * Pure staged request/response proof. This module cannot fetch, authorize or
 * store a Google token. Do not pass a browser fetch adapter: the existing repo
 * requires production writes via guarded server routes. The server-only
 * integration uses these exact request shapes after verified user OAuth
 * and trusted file selection; tests supply only synthetic responses.
 */
export type GoogleRequestPlan = Readonly<{ url: string; method: string; body?: unknown }>;
export type GoogleResponseFixture = Readonly<{ status: number; data?: unknown }>;

export function planGoogleOwnerSheet(input: {
  config: unknown; origin: string; pastedUrl: string; ownerConfirmed: boolean; headerVersion?: HeaderVersion;
  selectedFile: { id: string; mimeType: string }; grantedScope: string;
  // Only the guarded server may provide a network responder; tests mock it.
  respond: (plan: GoogleRequestPlan) => Promise<GoogleResponseFixture>;
}): OwnerGooglePlan {
  if (!input.ownerConfirmed || input.grantedScope !== GOOGLE_OWNER_DRIVE_SCOPE ||
      !googleOwnerSetupAvailable(input.config, input.origin)) {
    hold("GOOGLE_OWNER_SETUP_UNAVAILABLE");
  }
  const version = input.headerVersion ?? "v1";
  if (version !== "v1" && version !== "v2") hold("WORKSHEET_LAYOUT_UNCONFIRMED");
  const headers = version === "v2" ? GOOGLE_DELIVERY_FIELDS_V2 : GOOGLE_DELIVERY_FIELDS;
  const newMarker = version === "v2" ? "v3" : "v2";
  const config = Object.freeze({ ...input.config });
  const scope = parseSheetUrl(input.pastedUrl);
  if (input.selectedFile.id !== scope.fileId || input.selectedFile.mimeType !== MIME) {
    hold("SELECTED_FILE_MISMATCH");
  }
  const drive = `https://www.googleapis.com/drive/v3/files/${scope.fileId}`;
  const sheets = `https://sheets.googleapis.com/v4/spreadsheets/${scope.fileId}`;
  let running = false, closed = false;
  const close = () => { closed = true; };

  async function request(url: string, method = "GET", body?: unknown, missing = false): Promise<ObjectValue | null> {
    if (closed) hold("GOOGLE_SETUP_CLOSED");
    try {
      const response = await input.respond(Object.freeze({ url, method, ...(body === undefined ? {} : { body }) }));
      if (missing && response.status === 404) return null;
      if (response.status !== 200) hold("GOOGLE_RESPONSE_UNCONFIRMED");
      const serialized = JSON.stringify(response.data);
      if (!serialized || new TextEncoder().encode(serialized).length > MAX_RESPONSE) hold("GOOGLE_RESPONSE_TOO_LARGE");
      return record(response.data);
    } catch (error) {
      if (error instanceof GoogleSetupHeld) throw error;
      hold("GOOGLE_RESPONSE_UNCONFIRMED");
    }
  }
  async function getObject(url: string, method = "GET", body?: unknown) {
    const result = await request(url, method, body);
    if (!result) hold("GOOGLE_RESPONSE_UNCONFIRMED");
    return result;
  }
  async function metadata(): Promise<WorksheetGrid[]> {
    const result = await getObject(sheets + "?fields=spreadsheetId,sheets(properties(sheetId,title,sheetType,gridProperties(rowCount,columnCount))" +
      (version === "v2" ? ",conditionalFormats(ranges,booleanRule(condition(type,values(userEnteredValue)),format(backgroundColorStyle,textFormat(bold)))" + ")" : "") + ")");
    if (result.spreadsheetId !== scope.fileId || !Array.isArray(result.sheets)) hold("WORKSHEET_SCOPE_UNCONFIRMED");
    const choices = result.sheets.map(raw => {
      const item = record(raw), p = record(item.properties);
      const conditionalFormats = version === "v2" && Object.hasOwn(item, "conditionalFormats") ? item.conditionalFormats : [];
      if (!Array.isArray(conditionalFormats)) hold("WORKSHEET_LAYOUT_UNCONFIRMED");
      if (!integer(p.sheetId) || !text(p.title) || !p.title || p.title.length > 120) hold("WORKSHEET_SCOPE_UNCONFIRMED");
      if (p.sheetType === "GRID") {
        const grid = record(p.gridProperties);
        if (!integer(grid.rowCount) || grid.rowCount === 0 ||
            !integer(grid.columnCount) || grid.columnCount === 0) hold("WORKSHEET_SCOPE_UNCONFIRMED");
        return { sheetId: p.sheetId, title: p.title, type: p.sheetType,
          rowCount: grid.rowCount, columnCount: grid.columnCount, conditionalFormats };
      }
      return { sheetId: p.sheetId, title: p.title, type: p.sheetType, rowCount: 0, columnCount: 0, conditionalFormats };
    });
    if (new Set(choices.map(c => c.sheetId)).size !== choices.length ||
        new Set(choices.map(c => c.title)).size !== choices.length) hold("WORKSHEET_SCOPE_UNCONFIRMED");
    return choices.filter(c => c.type === "GRID" && (scope.gid === null || c.sheetId === scope.gid))
      .map(c => Object.freeze({ sheetId: c.sheetId, title: c.title, rowCount: c.rowCount, columnCount: c.columnCount, conditionalFormats: c.conditionalFormats }));
  }
  async function ensureFile() {
    const file = await getObject(drive + "?fields=id,mimeType,trashed,isAppAuthorized,capabilities(canShare)&supportsAllDrives=true");
    if (file.id !== scope.fileId || file.mimeType !== MIME || file.trashed !== false || file.isAppAuthorized !== true ||
        record(file.capabilities).canShare !== true) hold("OWNER_CANNOT_SHARE_SELECTED_FILE");
  }
  async function assertWorksheet(choice: WorksheetChoice) {
    const grid = (await metadata()).find(c => c.sheetId === choice.sheetId && c.title === choice.title);
    if (!grid) hold("WORKSHEET_SCOPE_UNCONFIRMED");
    return grid;
  }
  function fullA1Range(value: unknown, grid: WorksheetGrid): boolean {
    if (!text(value)) return false;
    const quote = "'" + grid.title.replaceAll("'", "''") + "'";
    let column = "", count = grid.columnCount;
    while (count > 0) {
      count -= 1;
      column = String.fromCharCode(65 + count % 26) + column;
      count = Math.floor(count / 26);
    }
    const fullRanges = [grid.title, quote];
    for (const title of [grid.title, quote]) {
      fullRanges.push(title + "!A1:" + column + grid.rowCount, title + "!A:" + column,
        title + "!A1:" + column, title + "!1:" + grid.rowCount);
    }
    return fullRanges.includes(value);
  }
  async function rows(grid: WorksheetGrid): Promise<unknown[][]> {
    const { sheetId } = grid;
    const filter = { gridRange: { sheetId } };
    const result = await getObject(sheets + "/values:batchGetByDataFilter", "POST", {
      dataFilters: [filter], majorDimension: "ROWS", valueRenderOption: "FORMULA",
    });
    if (result.spreadsheetId !== scope.fileId || !Array.isArray(result.valueRanges) ||
        result.valueRanges.length !== 1) hold("WORKSHEET_CONTENT_UNCONFIRMED");
    const range = record(result.valueRanges[0]);
    if (!Array.isArray(range.dataFilters) || range.dataFilters.length !== 1) hold("WORKSHEET_CONTENT_UNCONFIRMED");
    const matched = record(range.dataFilters[0]), matchedGrid = record(matched.gridRange);
    // Google echoes matching DataFilters. Any explicit row/column bound,
    // alternate selector or extra key is not the requested unbounded grid.
    if (Object.keys(matched).length !== 1 || Object.keys(matchedGrid).length !== 1 ||
        matchedGrid.sheetId !== sheetId) hold("WORKSHEET_CONTENT_UNCONFIRMED");
    const data = record(range.valueRange), values = Object.hasOwn(data, "values") ? data.values : [];
    if (!fullA1Range(data.range, grid) || data.majorDimension !== "ROWS" || !Array.isArray(values) ||
        values.length > grid.rowCount ||
        values.some(row => Array.isArray(row) && row.length > grid.columnCount) ||
        values.some(row => !Array.isArray(row) || row.some(cell => !["string", "number", "boolean"].includes(typeof cell)))) {
      hold("WORKSHEET_CONTENT_UNCONFIRMED");
    }
    return values;
  }
  async function writer() {
    const permissions = drive + "/permissions";
    const list = async () => {
      const result = await getObject(permissions + "?fields=nextPageToken,permissions(id,type,role,emailAddress,deleted)&pageSize=100&supportsAllDrives=true");
      if (result.nextPageToken || !Array.isArray(result.permissions)) hold("GOOGLE_PERMISSION_SCOPE_UNCONFIRMED");
      const entries = result.permissions.map(record);
      // Drive documents emailAddress for user/group. A nondeleted user with
      // missing identity cannot establish that no matching service writer exists.
      if (entries.some(p => p.type === "user" && p.deleted !== true &&
          (!text(p.emailAddress) || p.emailAddress.length > 320 || !/^[^\s@]+@[^\s@]+$/.test(p.emailAddress)))) {
        hold("GOOGLE_PERMISSION_SCOPE_UNCONFIRMED");
      }
      const matches = entries.filter(p => typeof p.emailAddress === "string" &&
        p.emailAddress.toLowerCase() === config.serviceAccountEmail.toLowerCase());
      if (matches.length > 1) hold("GOOGLE_PERMISSION_SCOPE_UNCONFIRMED");
      if (!matches.length) return null;
      const permission = matches[0];
      if (permission.type !== "user" || permission.deleted === true || permission.role !== "writer" ||
          !text(permission.id) || !permission.id) hold("EXISTING_PERMISSION_NEEDS_REVIEW");
      return permission;
    };
    let permission = await list();
    if (!permission) {
      // One-way file-wide claim serializes Drive permission creation even when
      // two operators selected different worksheet IDs. Only a positive exact
      // acknowledgement authorizes the single write; existing/lost claim can
      // only read back permission, not retry grant.
      const claim = fileMarkerFor();
      if (await fileMarker()) {
        permission = await list();
        if (!permission) hold("WRITER_SETUP_HELD");
        return;
      }
      let acknowledged = false;
      try {
        const outcome = await getObject(sheets + ":batchUpdate", "POST", {
          requests: [{ createDeveloperMetadata: { developerMetadata: claim } }],
        });
        const replies = outcome.replies;
        if (outcome.spreadsheetId === scope.fileId && Array.isArray(replies) && replies.length === 1) {
          acknowledged = validMarker(record(record(replies[0]).createDeveloperMetadata).developerMetadata, claim, "SPREADSHEET");
        }
      } catch { /* No mutation retry; exact permission readback only. */ }
      if (!acknowledged || !(await fileMarker())) {
        permission = await list();
        if (!permission) hold("WRITER_SETUP_HELD");
        return;
      }
      // A preexisting grant may have appeared independently. Never create
      // after confirmed permission now exists.
      permission = await list();
      if (permission) return;
      permission = await getObject(permissions + "?supportsAllDrives=true&sendNotificationEmail=false&fields=id,type,role,emailAddress",
        "POST", { type: "user", role: "writer", emailAddress: config.serviceAccountEmail });
      if (!text(permission.id) || !permission.id || permission.type !== "user" || permission.role !== "writer" ||
          !text(permission.emailAddress) || permission.emailAddress.toLowerCase() !== config.serviceAccountEmail.toLowerCase()) {
        hold("GOOGLE_PERMISSION_SCOPE_UNCONFIRMED");
      }
    }
    if ((await list())?.id !== permission.id) hold("GOOGLE_PERMISSION_SCOPE_UNCONFIRMED");
  }
  function headerOf(values: unknown[][]): string[] {
    const header = values[0];
    if (!header || header.some(c => !text(c)) || new Set(header).size !== header.length ||
        values.slice(1).some(row => row.length > header.length || equal(row, header)) ||
        values.slice(1, -1).some(row => !row.some(c => c !== ""))) hold("EXISTING_HEADERS_NEED_REVIEW");
    // Same core aliases as existing server. Exact one match, no guessed meaning.
    const normalized = (header as string[]).map(c => c.toLowerCase().replace(/[^a-z0-9]+/g, " ").trim());
    const required = [["job title", "title", "role", "position"],
      ["company name", "company", "employer"], ["job link", "link", "url", "application link", "apply link"]];
    if (required.some(aliases => normalized.filter(c => aliases.includes(c)).length !== 1)) hold("EXISTING_HEADERS_NEED_REVIEW");
    return header as string[];
  }
  function equal(a: unknown, b: unknown) { return JSON.stringify(a) === JSON.stringify(b); }
  function markerId(key: string, suffix: string) {
    // Stable positive spreadsheet-scoped ID; a collision holds, never uses a
    // different ID. PROJECT visibility does not authenticate the marker.
    let hash = 2166136261;
    for (const char of key + ":" + suffix) hash = Math.imul(hash ^ char.charCodeAt(0), 16777619);
    return (hash >>> 0) % 2147483647 + 1;
  }
  function markerFor(sheetId: number, version: HeaderMarker = newMarker) {
    return { metadataId: markerId(MARKER_KEY, String(sheetId)), metadataKey: MARKER_KEY, metadataValue: version,
      visibility: "PROJECT", location: { sheetId } };
  }
  function fileMarkerFor() {
    return { metadataId: markerId(FILE_MARKER_KEY, "spreadsheet"), metadataKey: FILE_MARKER_KEY,
      metadataValue: "v1", visibility: "PROJECT", location: { spreadsheet: true } };
  }
  function validMarker(raw: unknown, expected: ObjectValue, type: "SHEET" | "SPREADSHEET") {
    const result = record(raw), location = record(result.location);
    const target = record(expected.location);
    return result.metadataId === expected.metadataId && result.metadataKey === expected.metadataKey &&
      result.metadataValue === expected.metadataValue && result.visibility === "PROJECT" && location.locationType === type &&
      (type === "SHEET" ? location.sheetId === target.sheetId : location.spreadsheet === true);
  }
  async function fileMarker(): Promise<boolean> {
    const expected = fileMarkerFor();
    const result = await request(sheets + "/developerMetadata/" + expected.metadataId, "GET", undefined, true);
    if (!result) return false;
    if (!validMarker(result, expected, "SPREADSHEET")) hold("WRITER_MARKER_CONFLICT");
    return true;
  }
  async function marker(sheetId: number): Promise<HeaderMarker | null> {
    const expected = markerFor(sheetId);
    const result = await request(sheets + "/developerMetadata/" + expected.metadataId, "GET", undefined, true);
    if (!result) return null;
    for (const version of ["v1", "v2", "v3"] as const) {
      if (validMarker(result, markerFor(sheetId, version), "SHEET")) return version;
    }
    hold("HEADER_MARKER_CONFLICT");
  }

  return {
    close,
    async worksheets() {
      await ensureFile();
      return (await metadata()).map(({ sheetId, title }) => ({ sheetId, title }));
    },
    async prepare(rawChoice) {
      if (running) hold("GOOGLE_SETUP_IN_PROGRESS");
      if (!integer(rawChoice.sheetId) || !text(rawChoice.title)) hold("WORKSHEET_SCOPE_UNCONFIRMED");
      const choice = Object.freeze({ sheetId: rawChoice.sheetId, title: rawChoice.title });
      running = true;
      try {
        await ensureFile();
        const beforeGrid = await assertWorksheet(choice);
        const before = await rows(beforeGrid);
        const priorMarker = await marker(choice.sheetId);
        // Match marker/layout before interpreting the existing header. This
        // also recognizes mixed-deployment races without another mutation.
        if (priorMarker && !equal(before[0], priorMarker === "v3" ? GOOGLE_DELIVERY_FIELDS_V2 : GOOGLE_DELIVERY_FIELDS)) {
          hold("HEADER_MARKER_CONFLICT");
        }
        const header = before.length ? headerOf(before) : [...headers];
        const actualV2 = exactV2DeliveryLayout(header);
        // V2 is a preference only for a new empty tab; an existing V1/legacy
        // header remains V1 and is not upgraded.
        if (hasDeliveredOnHeader(header) && (version !== "v2" || !actualV2)) hold("WORKSHEET_LAYOUT_UNCONFIRMED");
        if (version === "v2" && ((!before.length && beforeGrid.conditionalFormats.length) ||
            (priorMarker === "v3" && !exactDayRule(beforeGrid.conditionalFormats, choice.sheetId)))) {
          hold("WORKSHEET_LAYOUT_UNCONFIRMED");
        }
        await writer();
        const currentGrid = await assertWorksheet(choice);
        if (!equal(await rows(currentGrid), before)) hold("WORKSHEET_CHANGED_DURING_SETUP");
        if (!before.length && version === "v2" && currentGrid.conditionalFormats.length) hold("WORKSHEET_LAYOUT_UNCONFIRMED");
        if (!before.length) {
          // Explicit deterministic metadata ID duplicate causes the *whole*
          // batch (including appendCells) to fail atomically. Not a human-edit CAS.
          try {
            await getObject(sheets + ":batchUpdate", "POST", { requests: [
              { createDeveloperMetadata: { developerMetadata: markerFor(choice.sheetId) } },
              { appendCells: { sheetId: choice.sheetId, fields: "userEnteredValue,userEnteredFormat",
                // Format only the newly appended headers, never a fixed
                // existing row. No formulas, sheet/column property changes
                // or legacy restyling.
                rows: [{ values: headers.map(h => ({
                  userEnteredValue: { stringValue: h },
                  userEnteredFormat: {
                    backgroundColorStyle: { rgbColor: { red: 0.08, green: 0.31, blue: 0.22 } },
                    textFormat: { bold: true, fontSize: 11, foregroundColorStyle: { rgbColor: { red: 1, green: 1, blue: 1 } } },
                    verticalAlignment: "MIDDLE", wrapStrategy: "WRAP",
                  },
                })) }] } },
              ...(version === "v2" ? [{ addConditionalFormatRule: { rule: dayRule(choice.sheetId), index: 0 } }] : []),
            ] });
          } catch {
            // Lost ack or concurrent same marker: do not resend. Reconcile
            // only exact marker+header, no arbitrary retry or wider write.
            if (await marker(choice.sheetId) !== newMarker) hold("HEADER_INITIALIZATION_UNCONFIRMED");
          }
          if (await marker(choice.sheetId) !== newMarker) hold("HEADER_INITIALIZATION_UNCONFIRMED");
        }
        const afterGrid = await assertWorksheet(choice);
        if (!before.length && version === "v2") {
          // A concurrent human conditional rule is never deleted or replaced.
          // A single exact rule in the existing metadata read is required;
          // ambiguous outcomes hold, not another mutation.
          if (!exactDayRule(afterGrid.conditionalFormats, choice.sheetId)) {
            hold("HEADER_INITIALIZATION_UNCONFIRMED");
          }
        }
        const after = await rows(afterGrid);
        if (!equal(after, before.length ? before : [header])) hold("WORKSHEET_CHANGED_DURING_SETUP");
        const exactHeader = headerOf(after);
        const linkIndex = exactHeader.findIndex(c => ["job link", "link", "url", "application link", "apply link"]
          .includes(c.toLowerCase().replace(/[^a-z0-9]+/g, " ").trim()));
        return { access: "writer_confirmed", headers: exactHeader, existingRows: after.length - 1,
          existingLinkCells: after.slice(1).filter(row => Boolean(row[linkIndex])).length,
          initialized: !before.length, bindingStatus: "awaiting_registered_runtime_admission",
          ...(actualV2 ? { headerVersion: "v2" as const } : {}) };
      } finally { running = false; close(); }
    },
  };
}
