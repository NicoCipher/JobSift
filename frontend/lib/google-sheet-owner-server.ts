import { createHash, createHmac, randomBytes, timingSafeEqual } from "node:crypto";
import {
  GOOGLE_OWNER_DRIVE_SCOPE, GoogleSetupHeld, googleOwnerSetupAvailable, parseSheetUrl,
  planGoogleOwnerSheet, type GoogleOwnerConfig, type GoogleRequestPlan, type GoogleResponseFixture,
} from "./google-sheet-owner-access";

const TOKEN_URL = "https://oauth2.googleapis.com/token";
const MIME = "application/vnd.google-apps.spreadsheet";
const MAX_RESPONSE = 2 * 1024 * 1024;
const STATE_TTL = 5 * 60 * 1000;
type ServerConfig = { public: GoogleOwnerConfig; secret: string; signingKey: Buffer };
type OwnerProof = {
  v: 1; phase: "start" | "picker"; owner: string; url: string; pin: string;
  nonce: string; expires: number; tokenHash?: string;
};
const digest = (value: string) => createHash("sha256").update(value).digest("hex");
function fail(code: string): never { throw new GoogleSetupHeld(code); }
function object(value: unknown): Record<string, unknown> {
  if (!value || typeof value !== "object" || Array.isArray(value)) fail("GOOGLE_RESPONSE_UNCONFIRMED");
  return value as Record<string, unknown>;
}
function fixedString(value: unknown, max: number): value is string {
  return typeof value === "string" && value.length > 0 && value.length <= max && value.trim() === value;
}
function exactKeys(value: Record<string, unknown>, keys: string[]) {
  return Object.keys(value).length === keys.length && keys.every(k => Object.hasOwn(value, k));
}

/** Server-only config, no default admission. Do not add NEXT_PUBLIC credentials. */
export function googleOwnerServerConfig(env: NodeJS.ProcessEnv, origin: string): ServerConfig | null {
  if (env.JOBSIFT_GOOGLE_OWNER_SETUP_ENABLED !== "true") return null;
  const config = { enabled: true as const, clientId: env.JOBSIFT_GOOGLE_OAUTH_CLIENT_ID,
    pickerApiKey: env.JOBSIFT_GOOGLE_PICKER_API_KEY, projectNumber: env.JOBSIFT_GOOGLE_PROJECT_NUMBER,
    origin: env.JOBSIFT_GOOGLE_OWNER_ORIGIN, serviceAccountEmail: env.JOBSIFT_GOOGLE_DELIVERY_SERVICE_ACCOUNT_EMAIL };
  const secret = env.JOBSIFT_GOOGLE_OAUTH_CLIENT_SECRET;
  const key = env.JOBSIFT_OWNER_SESSION_SECRET;
  if (!googleOwnerSetupAvailable(config, origin) || !fixedString(secret, 256) ||
      !key || !/^[A-Za-z0-9_-]{43}$/.test(key)) return null;
  const rootKey = Buffer.from(key, "base64url");
  if (rootKey.length !== 32 || rootKey.toString("base64url") !== key) return null;
  // Domain separation from the existing owner session MAC.
  const signingKey = createHmac("sha256", rootKey).update("jobsift-google-picker-state-v1").digest();
  return { public: config, secret, signingKey };
}
const pin = (config: ServerConfig) => digest(JSON.stringify(config.public));
function sign(config: ServerConfig, proof: OwnerProof) {
  const value = Buffer.from(JSON.stringify(proof)).toString("base64url");
  return value + "." + createHmac("sha256", config.signingKey).update(value).digest("base64url");
}
function verify(config: ServerConfig, raw: unknown, phase: OwnerProof["phase"], ownerCookie: string, now: number): OwnerProof {
  if (!fixedString(raw, 4096)) fail("GOOGLE_OWNER_PROOF_UNCONFIRMED");
  const [part, sig, ...extra] = raw.split(".");
  if (extra.length || !part || !sig || !/^[A-Za-z0-9_-]{43}$/.test(sig)) fail("GOOGLE_OWNER_PROOF_UNCONFIRMED");
  const expected = createHmac("sha256", config.signingKey).update(part).digest("base64url");
  if (!timingSafeEqual(Buffer.from(sig), Buffer.from(expected))) fail("GOOGLE_OWNER_PROOF_UNCONFIRMED");
  let result: OwnerProof;
  try { result = JSON.parse(Buffer.from(part, "base64url").toString("utf8")); }
  catch { return fail("GOOGLE_OWNER_PROOF_UNCONFIRMED"); }
  if (result.v !== 1 || result.phase !== phase || result.owner !== digest(ownerCookie) ||
      result.pin !== pin(config) || !Number.isSafeInteger(result.expires) ||
      result.expires <= now || result.expires > now + STATE_TTL ||
      !/^[0-9a-f]{48}$/.test(result.nonce)) fail("GOOGLE_OWNER_PROOF_UNCONFIRMED");
  return result;
}

/** Bounded fixed-target Google HTTPS response, no retries, redirects or tokens in URL. */
async function boundedResponse(response: Response): Promise<GoogleResponseFixture> {
  if (response.status !== 200) { await response.body?.cancel(); return { status: response.status }; }
  if (response.headers.get("content-type")?.split(";")[0].trim() !== "application/json" || !response.body) {
    fail("GOOGLE_RESPONSE_UNCONFIRMED");
  }
  const reader = response.body.getReader(), decoder = new TextDecoder("utf-8", { fatal: true });
  let length = 0, text = "";
  try {
    while (true) {
      const data = await reader.read();
      if (data.done) break;
      length += data.value.byteLength;
      if (length > MAX_RESPONSE) { await reader.cancel(); fail("GOOGLE_RESPONSE_TOO_LARGE"); }
      text += decoder.decode(data.value, { stream: true });
    }
    return { status: 200, data: JSON.parse(text + decoder.decode()) };
  } finally { reader.releaseLock(); }
}
function googleFetch(fetcher: typeof fetch, url: string, init: RequestInit) {
  return fetcher(url, { ...init, redirect: "error", credentials: "omit", cache: "no-store",
    referrerPolicy: "no-referrer", signal: AbortSignal.timeout(20000) });
}
function secureTransport(fetcher: typeof fetch, token: string, url: string, expires: number, clock: () => number) {
  const { fileId } = parseSheetUrl(url);
  const drive = "/drive/v3/files/" + fileId;
  const sheets = "/v4/spreadsheets/" + fileId;
  return async (plan: GoogleRequestPlan) => {
    if (clock() >= expires) fail("GOOGLE_CONSENT_EXPIRED");
    const address = new URL(plan.url);
    const allowed =
      address.origin === "https://www.googleapis.com" && (
        (address.pathname === drive && plan.method === "GET") ||
        (address.pathname === drive + "/permissions" && ["GET", "POST"].includes(plan.method))) ||
      address.origin === "https://sheets.googleapis.com" && (
        (address.pathname === sheets && plan.method === "GET") ||
        (address.pathname.startsWith(sheets + "/developerMetadata/") && plan.method === "GET" &&
          /^[1-9][0-9]{0,9}$/.test(address.pathname.slice((sheets + "/developerMetadata/").length))) ||
        ([sheets + "/values:batchGetByDataFilter", sheets + ":batchUpdate"].includes(address.pathname) && plan.method === "POST"));
    if (!allowed || address.username || address.password || address.hash) fail("GOOGLE_REQUEST_SCOPE_UNCONFIRMED");
    return boundedResponse(await googleFetch(fetcher, plan.url, {
      method: plan.method, headers: { Authorization: "Bearer " + token, Accept: "application/json",
        ...(plan.body === undefined ? {} : { "Content-Type": "application/json" }) },
      ...(plan.body === undefined ? {} : { body: JSON.stringify(plan.body) }),
    }));
  };
}

/** Called only by signed same-origin owner BFF; injectable transport for offline proof.
 * No DB, registered delivery, workflow dispatch, browser mutation or token persistence. */
export async function handleGoogleOwnerAction(input: {
  config: ServerConfig; ownerCookie: string; value: unknown; fetcher: typeof fetch; clock?: () => number;
}): Promise<Record<string, unknown>> {
  const { config, ownerCookie, fetcher } = input;
  const clock = input.clock ?? Date.now;
  const now = clock();
  const data = object(input.value);
  if (data.action === "start") {
    if (!exactKeys(data, ["action", "spreadsheet_url", "consent"]) || data.consent !== true ||
        !fixedString(data.spreadsheet_url, 2048)) fail("GOOGLE_CONSENT_UNCONFIRMED");
    const { fileId, gid } = parseSheetUrl(data.spreadsheet_url);
    const url = `https://docs.google.com/spreadsheets/d/${fileId}/edit${gid === null ? "" : "#gid=" + gid}`;
    const state = sign(config, { v: 1, phase: "start", owner: digest(ownerCookie), url, pin: pin(config),
      nonce: randomBytes(24).toString("hex"), expires: now + STATE_TTL });
    return { state, config: config.public };
  }
  if (data.action === "exchange") {
    if (!exactKeys(data, ["action", "state", "code"]) || !fixedString(data.code, 2048) ||
        !/^[!-~]+$/.test(data.code)) fail("GOOGLE_CONSENT_UNCONFIRMED");
    const proof = verify(config, data.state, "start", ownerCookie, now);
    // GIS popup code uses exact calling origin as redirect_uri. Authorization
    // code is single-use at Google. Never persist or return any refresh token.
    const response = await boundedResponse(await googleFetch(fetcher, TOKEN_URL, {
      method: "POST", headers: { "Content-Type": "application/x-www-form-urlencoded", Accept: "application/json" },
      body: new URLSearchParams({ code: data.code, client_id: config.public.clientId,
        client_secret: config.secret, redirect_uri: config.public.origin, grant_type: "authorization_code" }),
    }));
    const token = object(response.data);
    if (response.status !== 200 || token.token_type !== "Bearer" || token.scope !== GOOGLE_OWNER_DRIVE_SCOPE ||
        !fixedString(token.access_token, 4096) || !/^[!-~]+$/.test(token.access_token) ||
        typeof token.expires_in !== "number" || !Number.isFinite(token.expires_in) || token.expires_in <= 0) {
      fail("GOOGLE_CONSENT_UNCONFIRMED");
    }
    const expiry = Math.min(proof.expires, now + token.expires_in * 1000);
    if (clock() >= expiry) fail("GOOGLE_CONSENT_EXPIRED");
    const pickerReceipt = sign(config, { ...proof, phase: "picker", expires: expiry, tokenHash: digest(token.access_token) });
    return { access_token: token.access_token, picker_receipt: pickerReceipt, expires_at: expiry };
  }
  if (data.action !== "inspect" && data.action !== "prepare") fail("GOOGLE_ACTION_UNAVAILABLE");
  const keys = ["action", "picker_receipt", "access_token", "selected_file_id"];
  if (data.action === "prepare") keys.push("sheet_id", "tab");
  if (!exactKeys(data, keys) || !fixedString(data.access_token, 4096) ||
      !/^[!-~]+$/.test(data.access_token) || !fixedString(data.selected_file_id, 128)) fail("GOOGLE_OWNER_PROOF_UNCONFIRMED");
  const proof = verify(config, data.picker_receipt, "picker", ownerCookie, now);
  if (proof.tokenHash !== digest(data.access_token) || parseSheetUrl(proof.url).fileId !== data.selected_file_id) {
    fail("GOOGLE_OWNER_PROOF_UNCONFIRMED");
  }
  const plan = planGoogleOwnerSheet({ config: config.public, origin: config.public.origin,
    ownerConfirmed: true, pastedUrl: proof.url, grantedScope: GOOGLE_OWNER_DRIVE_SCOPE,
    selectedFile: { id: data.selected_file_id, mimeType: MIME },
    respond: secureTransport(fetcher, data.access_token, proof.url, proof.expires, clock),
  });
  try {
    if (data.action === "inspect") return { worksheets: await plan.worksheets() };
    if (typeof data.sheet_id !== "number" || !fixedString(data.tab, 120)) fail("WORKSHEET_SCOPE_UNCONFIRMED");
    return await plan.prepare({ sheetId: data.sheet_id, title: data.tab });
  } finally { plan.close(); }
}
