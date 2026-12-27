import { readGooglePickerConfig, type GooglePickerConfig } from "./google-picker-client";

const endpoint = "/api/onboarding/google";
const genericFailure = "Google Sheet setup could not be confirmed. No delivery has been registered.";
const record = (value: unknown): Record<string, unknown> | null => value && typeof value === "object" && !Array.isArray(value) ? value as Record<string, unknown> : null;
const opaque = (value: unknown): value is string => typeof value === "string" && value.length > 0 && value.length <= 8192;

async function post(payload: Record<string, unknown>, fetcher: typeof fetch): Promise<Record<string, unknown>> {
  // Never persist/log the temporary OAuth code or token. Only send them to this fixed same-origin route.
  try {
    const response = await fetcher(endpoint, {
      method: "POST", credentials: "same-origin", cache: "no-store", redirect: "error",
      headers: { "Content-Type": "application/json", "X-Requested-With": "XMLHttpRequest" },
      body: JSON.stringify(payload),
    });
    const body = record(await response.json());
    if (!response.ok || !body) throw new Error(genericFailure);
    return body;
  } catch { throw new Error(genericFailure); }
}

export async function getGoogleSetupConfig(origin: string, fetcher: typeof fetch = fetch): Promise<GooglePickerConfig | null> {
  try {
    const response = await fetcher(endpoint, { credentials: "same-origin", cache: "no-store", redirect: "error" });
    const body = record(await response.json());
    return response.ok && body?.available === true ? readGooglePickerConfig(body.config, origin) : null;
  } catch { return null; }
}

export async function startGoogleSetup(url: string, config: GooglePickerConfig, fetcher: typeof fetch = fetch, clientName?: string): Promise<string> {
  const response = await post({ action: "start", spreadsheet_url: url, consent: true,
    ...(clientName === undefined ? {} : { client_name: clientName }),
    ...(config.headerVersion === "v2" ? { header_version: "v2" } : {}) }, fetcher);
  const observed = readGooglePickerConfig(response.config, config.origin);
  if (!opaque(response.state) || !observed || observed.headerVersion !== config.headerVersion || Object.entries(config).some(([key, value]) => observed[key as keyof GooglePickerConfig] !== value)) throw new Error(genericFailure);
  return response.state;
}

type GoogleSession = { access_token: string; picker_receipt: string; expires_at: number };
export async function exchangeGoogleSetup(state: string, code: string, fetcher: typeof fetch = fetch): Promise<GoogleSession> {
  const response = await post({ action: "exchange", state, code }, fetcher);
  if (!opaque(response.access_token) || !opaque(response.picker_receipt) || !Number.isSafeInteger(response.expires_at) ||
      typeof response.expires_at !== "number" || response.expires_at <= Date.now() || response.expires_at > Date.now() + 300000) throw new Error(genericFailure);
  return { access_token: response.access_token, picker_receipt: response.picker_receipt, expires_at: response.expires_at };
}

function liveSession(session: GoogleSession) {
  if (session.expires_at <= Date.now()) throw new Error("Google access expired. Connect the same Sheet again.");
  return { access_token: session.access_token, picker_receipt: session.picker_receipt };
}

export async function findGoogleSetupTab(session: GoogleSession, id: string, tab: string, fetcher: typeof fetch = fetch): Promise<number> {
  const response = await post({ action: "inspect", ...liveSession(session), selected_file_id: id }, fetcher);
  if (!Array.isArray(response.worksheets)) throw new Error(genericFailure);
  const worksheets = response.worksheets.map(record);
  if (worksheets.some((item) => !item || typeof item.title !== "string" || typeof item.sheetId !== "number" || !Number.isSafeInteger(item.sheetId) || item.sheetId < 0) ||
      new Set(worksheets.map((item) => item?.sheetId)).size !== worksheets.length) throw new Error(genericFailure);
  const matched = worksheets.filter((item) => item?.title === tab);
  if (matched.length !== 1 || typeof matched[0]?.sheetId !== "number") throw new Error("That tab was not confirmed in the selected Sheet. Check the tab name and connect again.");
  return matched[0].sheetId;
}

export type GooglePreparationWitness = Readonly<{
  witness: string; requestId: string; expiresAt: number; headerSha256: string; headers: string[];
}>;
export async function prepareGoogleSetup(session: GoogleSession, id: string, sheetId: number, tab: string, fetcher: typeof fetch = fetch) {
  const response = await post({ action: "prepare", ...liveSession(session), selected_file_id: id, sheet_id: sheetId, tab }, fetcher);
  if (response.access !== "writer_confirmed" || response.bindingStatus !== "awaiting_registered_runtime_admission" ||
      !Array.isArray(response.headers) || !response.headers.every((item) => typeof item === "string") ||
      typeof response.initialized !== "boolean" || typeof response.existingRows !== "number" || !Number.isSafeInteger(response.existingRows) || response.existingRows < 0 ||
      typeof response.existingLinkCells !== "number" || !Number.isSafeInteger(response.existingLinkCells) || response.existingLinkCells < 0) throw new Error(genericFailure);
  const fields = ["preparation_witness", "registration_request_id", "preparation_expires_at", "header_sha256"];
  if (!fields.some(key => Object.hasOwn(response, key))) return { initialized: response.initialized };
  if (!opaque(response.preparation_witness) || typeof response.registration_request_id !== "string" ||
      !/^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/.test(response.registration_request_id) ||
      typeof response.header_sha256 !== "string" || !/^[0-9a-f]{64}$/.test(response.header_sha256) ||
      typeof response.preparation_expires_at !== "number" || !Number.isSafeInteger(response.preparation_expires_at) ||
      response.preparation_expires_at <= Date.now() || response.preparation_expires_at > session.expires_at) {
    throw new Error(genericFailure);
  }
  const preparation: GooglePreparationWitness = {
    witness: response.preparation_witness, requestId: response.registration_request_id,
    expiresAt: response.preparation_expires_at, headerSha256: response.header_sha256,
    headers: response.headers as string[],
  };
  return { initialized: response.initialized, preparation };
}
