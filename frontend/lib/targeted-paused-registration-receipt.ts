import { decryptProvisioningPayload } from "./provisioning-crypto";

const RECEIPT = "JOBSIFT_PAUSED_REGISTRATION_RECEIPT_CIPHERTEXT=";
const STATUS = "MANUAL_REGISTRATION=";
const STAGE = "MANUAL_REGISTRATION_STAGE=";
const MAX_LOG_BYTES = 1024 * 1024;
const uuid4 = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;
const sha256 = /^[0-9a-f]{64}$/;
type ExpectedRegistration = Readonly<{
  runId: string; headSha: string; requestId: string; requestSha256: string;
  clientName: string; spreadsheetId: string; sheetId: number; tabName: string; headerSha256: string;
}>;
type RunMetadata = Readonly<{
  id: string; runAttempt: number; headSha: string; headBranch: string; event: string;
  conclusion: string; repositoryId: string; actorId: string;
}>;
function record(value: unknown): Record<string, unknown> | null {
  return value && typeof value === "object" && !Array.isArray(value) ? value as Record<string, unknown> : null;
}
function exact(value: Record<string, unknown>, keys: string[]) {
  return Object.keys(value).length === keys.length && keys.every(key => Object.hasOwn(value, key));
}
/** Decode one already-authorized, server-pinned run only.
 *
 * This does not fetch logs, authenticate a caller, or mint an operation/run
 * pin. The caller must independently establish owner authorization and exact
 * protected run metadata before fetching bounded private logs. A targeted
 * proof is not the complete operator catalogue and must never unlock controls.
 */
export function readTargetedPausedRegistration(
  logs: string, key: string, expected: ExpectedRegistration, run: RunMetadata,
) {
  if (Buffer.byteLength(logs, "utf8") > MAX_LOG_BYTES ||
      !/^[1-9][0-9]{0,19}$/.test(expected.runId) || !/^[0-9a-f]{40}$/.test(expected.headSha) ||
      !uuid4.test(expected.requestId) || !sha256.test(expected.requestSha256) ||
      !sha256.test(expected.headerSha256) || !Number.isSafeInteger(expected.sheetId) || expected.sheetId < 0 ||
      run.id !== expected.runId || run.headSha !== expected.headSha || run.runAttempt !== 1 ||
      run.headBranch !== "diagnostic/manual-direct-registration-dec26" || run.event !== "workflow_dispatch" ||
      run.conclusion !== "success" || run.repositoryId !== "1356268330" || run.actorId !== "155632225") return null;
  const markers = new Map<string, string>();
  for (const raw of logs.replace(/\u001b\[[0-9;]*m/g, "").split("\n")) {
    const line = raw.trim().replace(/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z[ \t]+/, "");
    const marker = [RECEIPT, STATUS, STAGE].find(prefix => line.startsWith(prefix));
    if (!marker) continue;
    if (markers.has(marker)) return null;
    markers.set(marker, line.slice(marker.length));
  }
  const sealed = markers.get(RECEIPT);
  if (!sealed || sealed.length > 8192 || markers.has(STAGE) ||
      markers.get(STATUS) !== "REGISTERED_PAUSED_REVIEW_ONLY") return null;
  try {
    const privateText = decryptProvisioningPayload(key, sealed);
    const receipt = privateText ? record(JSON.parse(privateText)) : null;
    if (!receipt || !exact(receipt, ["schema_version", "operation", "request_id", "request_sha256",
      "run_id", "run_attempt", "head_sha", "catalogue_complete", "controls_available", "result"]) ||
      receipt.schema_version !== "paused-registration-receipt-v1" || receipt.operation !== "register_paused_client" ||
      receipt.request_id !== expected.requestId || receipt.request_sha256 !== expected.requestSha256 ||
      receipt.run_id !== expected.runId || receipt.run_attempt !== 1 || receipt.head_sha !== expected.headSha ||
      receipt.catalogue_complete !== false || receipt.controls_available !== false) return null;
    const result = record(receipt.result);
    if (!result || !exact(result, ["client_name", "destination_name", "profile_id", "delivery_mode", "daily_limit",
      "sheet_status", "brief_revision", "profile_status", "spreadsheet_id", "sheet_id", "tab_name", "header_sha256"]) ||
      result.client_name !== expected.clientName || result.destination_name !== expected.clientName + " Jobs" ||
      typeof result.profile_id !== "string" || !/^[0-9a-f]{16}$/.test(result.profile_id) ||
      result.profile_status !== "paused" || result.delivery_mode !== "review" || result.daily_limit !== 1 ||
      result.sheet_status !== "ready" || result.brief_revision !== 1 || result.spreadsheet_id !== expected.spreadsheetId ||
      result.sheet_id !== expected.sheetId || result.tab_name !== expected.tabName ||
      result.header_sha256 !== expected.headerSha256) return null;
    return {
      kind: "targeted_paused_registration" as const,
      request_id: expected.requestId,
      profile: { profile_id: result.profile_id, client_name: expected.clientName,
        destination_name: expected.clientName + " Jobs", profile_status: "paused" as const,
        delivery_mode: "review" as const, daily_quota: 1, sheet_status: "ready" as const },
      catalogue_complete: false as const,
      controls_available: false as const,
    };
  } catch {
    return null;
  }
}
