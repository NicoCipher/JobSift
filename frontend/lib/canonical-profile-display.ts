import { decryptProvisioningPayload } from "./provisioning-crypto";

const MARKER = "JOBSIFT_CANONICAL_PROFILE_DISPLAY_CIPHERTEXT=";
const WORKFLOW = ".github/workflows/client-delivery-control.yml";
type Obj = Record<string, unknown>;
function object(value: unknown): Obj | null {
  return value && typeof value === "object" && !Array.isArray(value) ? value as Obj : null;
}
function exact(value: Obj, keys: string[]) {
  return Object.keys(value).length === keys.length && keys.every(key => Object.hasOwn(value, key));
}

/** Isolated read-only decoder, not an authorization or ordinary state parser.
 * Expected metadata must come from independently authenticated protected run.
 * No current caller/issuer is installed. Never merge this into full catalogue. */
export function readCanonicalProfileDisplay(
  logs: string, key: string,
  expected: { runId: string; headSha: string; profileId: string; clientName: string; destinationName: string; pinSha256: string },
  run: { id: string; headSha: string; attempt: number; workflow: string; event: string;
    conclusion: string; headBranch: string; repositoryId: string; actorId: string },
) {
  if (Buffer.byteLength(logs, "utf8") > 1024 * 1024 ||
      !/^[1-9][0-9]{0,15}$/.test(expected.runId) ||
      !/^[0-9a-f]{40}$/.test(expected.headSha) || !/^[0-9a-f]{16}$/.test(expected.profileId) ||
      !/^[0-9a-f]{64}$/.test(expected.pinSha256) ||
      run.id !== expected.runId || run.headSha !== expected.headSha || run.attempt !== 1 ||
      run.workflow !== WORKFLOW || run.event !== "workflow_dispatch" || run.conclusion !== "success" ||
      run.headBranch !== "diagnostic/canonical-profile-once-dec27" || run.repositoryId !== "1356268330" || run.actorId !== "155632225") return null;
  const matches = logs.split("\n").map(line => line.trim().replace(/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z[ \t]+/, ""))
    .filter(line => line.startsWith(MARKER));
  if (matches.length !== 1 || matches[0].length > 8192) return null;
  const context = `jobsift-canonical-profile-display-v1:${expected.runId}:1:${expected.headSha}:${expected.profileId}`;
  try {
    const text = decryptProvisioningPayload(key, matches[0].slice(MARKER.length), context);
    const data = text ? object(JSON.parse(text)) : null;
    if (!data || !exact(data, ["schema_version","display_only","catalogue_complete","controls_available",
      "database","role","workflow","run_id","run_attempt","head_sha","pin_sha256","observed_at","truncated","profiles"]) ||
      data.schema_version !== "operator-state-v1" || data.display_only !== true ||
      data.catalogue_complete !== false || data.controls_available !== false || data.truncated !== true ||
      data.database !== "jobsift" || data.role !== "neondb_owner" || data.workflow !== WORKFLOW ||
      data.run_id !== expected.runId || data.run_attempt !== 1 || data.head_sha !== expected.headSha ||
      data.pin_sha256 !== expected.pinSha256 ||
      typeof data.observed_at !== "string" || !Number.isFinite(Date.parse(data.observed_at)) ||
      !Array.isArray(data.profiles) || data.profiles.length !== 1) return null;
    const p = object(data.profiles[0]);
    if (!p || !exact(p, ["profile_id","client_name","destination_name","profile_status","delivery_mode",
      "daily_quota","sheet_status","operator_managed","delivered_today","pending_batch"]) ||
      p.profile_id !== expected.profileId || p.client_name !== expected.clientName ||
      p.destination_name !== expected.destinationName ||
      (p.profile_status !== "paused" && p.profile_status !== "active") ||
      (p.delivery_mode !== "auto" && p.delivery_mode !== "review") ||
      typeof p.operator_managed !== "boolean" || typeof p.daily_quota !== "number" ||
      !Number.isInteger(p.daily_quota) || p.daily_quota < 1 || p.daily_quota > 2000 ||
      (p.sheet_status !== "ready" && p.sheet_status !== "disabled") ||
      p.delivered_today !== null || p.pending_batch !== null) return null;
    // Historical profile configuration is not automation/scheduler readiness.
    return { kind: "canonical_profile_display" as const,
      catalogue_complete: false as const, controls_available: false as const,
      observed_at: data.observed_at, profile: {
        profile_id: p.profile_id, client_name: p.client_name, destination_name: p.destination_name,
        profile_status: p.profile_status, delivery_mode: p.delivery_mode,
        daily_quota: p.daily_quota, sheet_status: p.sheet_status,
      }};
  } catch { return null; }
}
