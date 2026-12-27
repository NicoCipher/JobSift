import { readTargetedPausedRegistration } from "./targeted-paused-registration-receipt";

const REPO = "NicoCipher/JobSift";
const REPO_ID = 1356268330;
const OWNER_ID = 155632225;
const BRANCH = "diagnostic/manual-direct-registration-dec26";
const WORKFLOW = ".github/workflows/operator-client-provision.yml";
const ROOT = "https://api.github.com/repos/" + REPO;
const METADATA_CAP = 256 * 1024;
const LOG_CAP = 1024 * 1024;
type Obj = Record<string, unknown>;
type Pin = {
  runId: string; headSha: string; ref: string; attempt: number; repositoryId: string; ownerId: string;
  workflow: string; requestId: string; requestSha256: string; clientName: string;
  spreadsheetId: string; sheetId: number; tabName: string; headerSha256: string;
};
function object(value: unknown): Obj | null {
  return value && typeof value === "object" && !Array.isArray(value) ? value as Obj : null;
}
function exact(value: Obj, keys: string[]) {
  return Object.keys(value).length === keys.length && keys.every(key => Object.hasOwn(value, key));
}
function pin(raw: string): Pin | null {
  try {
    if (!raw || Buffer.byteLength(raw, "utf8") > 8192) return null;
    const value = object(JSON.parse(raw));
    if (!value || !exact(value, ["runId", "headSha", "ref", "attempt", "repositoryId", "ownerId",
      "workflow", "requestId", "requestSha256", "clientName", "spreadsheetId", "sheetId", "tabName", "headerSha256"])) return null;
    const p = value as unknown as Pin;
    const text = (item: unknown, max: number): item is string =>
      typeof item === "string" && item.length > 0 && item.length <= max && item.trim() === item;
    if (!text(p.runId, 16) || !/^[1-9][0-9]*$/.test(p.runId) || !Number.isSafeInteger(Number(p.runId)) ||
        !text(p.headSha, 40) || !/^[0-9a-f]{40}$/.test(p.headSha) ||
        p.ref !== "refs/heads/" + BRANCH || p.attempt !== 1 ||
        p.repositoryId !== String(REPO_ID) || p.ownerId !== String(OWNER_ID) || p.workflow !== WORKFLOW ||
        !text(p.requestId, 36) || !/^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/.test(p.requestId) ||
        !text(p.requestSha256, 64) || !/^[0-9a-f]{64}$/.test(p.requestSha256) ||
        !text(p.headerSha256, 64) || !/^[0-9a-f]{64}$/.test(p.headerSha256) ||
        !text(p.clientName, 120) || !text(p.tabName, 120) || !text(p.spreadsheetId, 128) ||
        !/^[A-Za-z0-9_-]+$/.test(p.spreadsheetId) ||
        !Number.isSafeInteger(p.sheetId) || p.sheetId < 0 || p.sheetId > 2147483647) return null;
    return p;
  } catch { return null; }
}
export async function bounded(response: Response, cap: number): Promise<string> {
  if (!response.ok || !response.body) throw new Error("Targeted receipt unavailable");
  const reader = response.body.getReader();
  const decoder = new TextDecoder("utf-8", { fatal: true });
  let size = 0, text = "";
  try {
    while (true) {
      const item = await reader.read();
      if (item.done) break;
      size += item.value.byteLength;
      if (size > cap) { await reader.cancel(); throw new Error("Targeted receipt unavailable"); }
      text += decoder.decode(item.value, { stream: true });
    }
    return text + decoder.decode();
  } finally { reader.releaseLock(); }
}
export function repoIdentity(value: unknown) {
  const r = object(value);
  return r?.id === REPO_ID && r.full_name === REPO && object(r.owner)?.id === OWNER_ID;
}
export function ownerIdentity(value: unknown) {
  const actor = object(value);
  return actor?.id === OWNER_ID && typeof actor.login === "string" && actor.login.toLowerCase() === "nicocipher";
}
export function validUtc(value: unknown): value is string {
  return typeof value === "string" && /^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{3})?Z$/.test(value) &&
    Number.isFinite(Date.parse(value)) &&
    [new Date(Date.parse(value)).toISOString(), new Date(Date.parse(value)).toISOString().replace(".000Z", "Z")].includes(value);
}
export function downloadHost(url: URL) {
  // The exact authenticated GitHub job-log endpoint supplies one short-lived
  // HTTPS redirect. Never forward Authorization to that storage host.
  return url.protocol === "https:" && !url.username && !url.password && !url.port && !url.hash &&
    (url.hostname.endsWith(".blob.core.windows.net") || url.hostname.endsWith(".actions.githubusercontent.com"));
}
/** Server-only, default-off, read-only display. No browser request ID accepted.
 * Caller must already authenticate the owner. A configured exact pin is not
 * permission for any registration, only to read this one confirmed receipt. */
export async function readPinnedTargetedRegistration(input: {
  rawPin: string; githubToken: string; provisioningKey: string; fetcher: typeof fetch;
}) {
  const p = pin(input.rawPin);
  if (!p || !input.githubToken || !input.provisioningKey) return null;
  const headers = { Accept: "application/vnd.github+json", Authorization: "Bearer " + input.githubToken,
    "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "JobSift-operator-control" };
  const request = (url: string, redirect: RequestRedirect, authorized: boolean) => input.fetcher(url, {
    method: "GET", headers: authorized ? headers : { Accept: "text/plain" },
    redirect, credentials: "omit", cache: "no-store", referrerPolicy: "no-referrer",
    signal: AbortSignal.timeout(10000),
  });
  const metadata = async (path: string) => object(JSON.parse(await bounded(
    await request(ROOT + path, "error", true), METADATA_CAP)));
  try {
    const run = await metadata("/actions/runs/" + p.runId);
    if (!run || run.id !== Number(p.runId) || run.run_attempt !== 1 || run.head_sha !== p.headSha ||
        run.head_branch !== BRANCH || run.path !== WORKFLOW || run.event !== "workflow_dispatch" ||
        run.status !== "completed" || run.conclusion !== "success" ||
        !repoIdentity(run.repository) || !repoIdentity(run.head_repository) ||
        !ownerIdentity(run.actor) || !ownerIdentity(run.triggering_actor) || !validUtc(run.updated_at)) return null;
    const confirmedRunUpdatedAt = run.updated_at as string;
    const catalogue = await metadata("/actions/runs/" + p.runId + "/attempts/1/jobs?per_page=100");
    if (!catalogue || catalogue.total_count !== 2 || !Array.isArray(catalogue.jobs) || catalogue.jobs.length !== 2) return null;
    const jobs = catalogue.jobs.map(object);
    if (jobs.some(job => !job || !Number.isSafeInteger(job.id) || Number(job.id) <= 0 ||
        job.run_id !== Number(p.runId) || job.run_attempt !== 1 || job.head_sha !== p.headSha ||
        job.status !== "completed" || job.conclusion !== "success") ||
        new Set(jobs.map(job => job?.id)).size !== 2) return null;
    const native = jobs.filter(job => job?.name === "native-rehearsal");
    const register = jobs.filter(job => job?.name === "register-once");
    if (native.length !== 1 || register.length !== 1) return null;
    const job = register[0]!;
    if (!Array.isArray(job.steps)) return null;
    const steps = job.steps.map(object).filter(step => step?.name === "Validate pinned scope and perform one registration");
    if (steps.length !== 1 || steps[0]?.status !== "completed" || steps[0]?.conclusion !== "success") return null;
    let logResponse = await request(ROOT + "/actions/jobs/" + String(job.id) + "/logs", "manual", true);
    if (logResponse.status === 302) {
      const location = logResponse.headers.get("location");
      await logResponse.body?.cancel();
      if (!location) return null;
      const url = new URL(location);
      if (!downloadHost(url)) return null;
      logResponse = await request(url.href, "error", false);
    }
    const logs = await bounded(logResponse, LOG_CAP);
    const receipt = readTargetedPausedRegistration(logs, input.provisioningKey, p, {
      id: p.runId, headSha: p.headSha, runAttempt: 1, headBranch: BRANCH,
      event: "workflow_dispatch", conclusion: "success", repositoryId: String(REPO_ID), actorId: String(OWNER_ID),
    });
    return receipt ? { receipt, confirmedRunUpdatedAt,
      expectedSheetUrl: "https://docs.google.com/spreadsheets/d/" + p.spreadsheetId + "/edit#gid=" + p.sheetId,
    } : null;
  } catch { return null; }
}
