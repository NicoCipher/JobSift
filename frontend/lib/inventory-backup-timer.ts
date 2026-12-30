import { createSign } from "node:crypto";

const repoId = 1356268330;
const repo = "NicoCipher/JobSift";
const workflow = "refresh-live-inventory.yml";
const base = "https://api.github.com";
const runPath = `/repos/${repo}/actions/workflows/${workflow}`;
const windowMs = 20 * 60 * 1000;

export type TimerResult = "disabled" | "outside-slot" | "workflow-paused" | "inventory-running" | "already-ran" | "history-uncertain" | "already-claimed" | "dispatched";
type Credentials = { appId: string; installationId: string; privateKey: string };
type Run = { id: number; event: string; status: string; conclusion: string | null; created_at: string; head_branch: string; display_title: string };
type Fetcher = typeof fetch;

function credentials(raw: string): Credentials {
  let value: unknown;
  try { value = JSON.parse(raw); } catch { throw new Error("Backup app configuration invalid"); }
  if (!value || typeof value !== "object") throw new Error("Backup app configuration invalid");
  const v = value as Partial<Credentials>;
  if (typeof v.appId !== "string" || !/^[1-9]\d*$/.test(v.appId) ||
      typeof v.installationId !== "string" || !/^[1-9]\d*$/.test(v.installationId) ||
      typeof v.privateKey !== "string" || !v.privateKey.includes("PRIVATE KEY-----")) {
    throw new Error("Backup app configuration invalid");
  }
  return v as Credentials;
}
function appJwt(c: Credentials, now: number): string {
  const encode = (v: object) => Buffer.from(JSON.stringify(v)).toString("base64url");
  const t = Math.floor(now / 1000);
  const payload = `${encode({ alg: "RS256", typ: "JWT" })}.${encode({ iat: t - 60, exp: t + 480, iss: c.appId })}`;
  try {
    const signature = createSign("RSA-SHA256").update(payload).end().sign(c.privateKey).toString("base64url");
    return `${payload}.${signature}`;
  } catch { throw new Error("Backup app signing unavailable"); }
}
async function call(fetcher: Fetcher, path: string, auth: string, method = "GET", body?: object): Promise<Response> {
  try {
    return await fetcher(`${base}${path}`, {
      method,
      cache: "no-store",
      redirect: "error",
      signal: AbortSignal.timeout(12_000),
      headers: { Accept: "application/vnd.github+json", Authorization: `Bearer ${auth}`, "Content-Type": "application/json", "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "JobSift-backup-timer" },
      ...(body ? { body: JSON.stringify(body) } : {}),
    });
  } catch { throw new Error("Backup GitHub request failed; outcome unknown"); }
}
async function getJson(response: Response): Promise<unknown> {
  if (!response.ok) throw new Error(`Backup GitHub request failed (${response.status})`);
  try { return await response.json(); } catch { throw new Error("Backup GitHub response invalid"); }
}
function record(value: unknown): Record<string, unknown> {
  if (!value || typeof value !== "object" || Array.isArray(value)) throw new Error("Backup GitHub response invalid");
  return value as Record<string, unknown>;
}
async function installationToken(c: Credentials, now: number, fetcher: Fetcher): Promise<string> {
  const tokenResponse = record(await getJson(await call(fetcher, `/app/installations/${c.installationId}/access_tokens`, appJwt(c, now), "POST", {
    repository_ids: [repoId], permissions: { actions: "write" },
  })));
  if (typeof tokenResponse.token !== "string" || !tokenResponse.token || record(tokenResponse.permissions).actions !== "write") throw new Error("Backup app token scope invalid");
  const result = record(await getJson(await call(fetcher, "/installation/repositories?per_page=100", tokenResponse.token)));
  if (result.total_count !== 1 || !Array.isArray(result.repositories) || result.repositories.length !== 1 || record(result.repositories[0]).id !== repoId || record(result.repositories[0]).full_name !== repo) throw new Error("Backup app repository scope invalid");
  return tokenResponse.token;
}
export function backupSlot(scheduledAt: Date, now: number): string | null {
  const ms = scheduledAt.getTime();
  if (!Number.isFinite(ms) || scheduledAt.getUTCMinutes() !== 55 || scheduledAt.getUTCSeconds() !== 0 || scheduledAt.getUTCMilliseconds() !== 0 || now < ms || now >= ms + windowMs) return null;
  return `timer-${scheduledAt.toISOString().slice(0,16).replace(/[-:]/g, "")}Z`;
}
function validRun(r: unknown): r is Run {
  if (!r || typeof r !== "object") return false;
  const x = r as Partial<Run>;
  return Number.isSafeInteger(x.id) && typeof x.event === "string" && typeof x.status === "string" && (x.conclusion === null || typeof x.conclusion === "string") && typeof x.created_at === "string" && Number.isFinite(Date.parse(x.created_at)) && typeof x.head_branch === "string" && typeof x.display_title === "string";
}
export function decideBackup(slot: string, scheduledAt: Date, history: unknown): TimerResult | null {
  const h = record(history);
  if (!Array.isArray(h.workflow_runs) || h.total_count !== h.workflow_runs.length || h.workflow_runs.length > 100 || !h.workflow_runs.every(validRun)) return "history-uncertain";
  const runs = h.workflow_runs as Run[];
  if (runs.some(r => r.status !== "completed")) return "inventory-running";
  // A successful primary from either scheduled opportunity this hour, or a
  // prior attempt for this exact timer slot, makes a second dispatch needless.
  const start = scheduledAt.getTime() - 36 * 60 * 1000;
  if (runs.some(r => r.head_branch === "main" && (r.display_title === `JobSift backup timer ${slot}` || (r.event === "schedule" && r.conclusion === "success" && Date.parse(r.created_at) >= start)))) return "already-ran";
  return null;
}
/** A deployment-specific no-op proof, isolated from every live timer slot. */
export function backupVerificationToken(env: NodeJS.ProcessEnv): string | null {
  const deployment = env.VERCEL_DEPLOYMENT_ID;
  if (env.VERCEL_ENV !== "production" || env.JOBSIFT_BACKUP_TIMER_APP || !deployment || !/^dpl_[A-Za-z0-9]+$/.test(deployment)) return null;
  return `jobsift-inventory-backup-verification:${deployment}`;
}
export async function runInventoryBackup(scheduledAt: Date, env: NodeJS.ProcessEnv, claimSlot: (slot: string) => Promise<boolean>, fetcher: Fetcher = fetch, clock: () => number = Date.now): Promise<TimerResult> {
  // The app is scoped to this single existing workflow; no DB/Sheets access.
  // No credential installed in preview, and no dispatch until production
  // secret and explicit existing workflow enable switch are configured.
  if (env.VERCEL_ENV !== "production" || !env.JOBSIFT_BACKUP_TIMER_APP) return "disabled";
  const now = clock();
  const slot = backupSlot(scheduledAt, now);
  if (!slot) return "outside-slot";
  const token = await installationToken(credentials(env.JOBSIFT_BACKUP_TIMER_APP), now, fetcher);
  const state = record(await getJson(await call(fetcher, runPath, token)));
  if (state.path !== `.github/workflows/${workflow}` || state.state !== "active") return "workflow-paused";
  const since = new Date(now - 24 * 60 * 60 * 1000).toISOString();
  const history = await getJson(await call(fetcher, `${runPath}/runs?per_page=100&created=${encodeURIComponent(`>=${since}`)}`, token));
  const decision = decideBackup(slot, scheduledAt, history);
  if (decision) return decision;
  if (!backupSlot(scheduledAt, clock())) return "outside-slot";
  // Reserve the slot atomically and permanently for its validity window before
  // sending a POST. If the caller crashes after claim, this slot is skipped;
  // duplicate wakeups cannot dispatch even if GitHub history stays stale.
  if (!await claimSlot(slot)) return "already-claimed";
  if (!backupSlot(scheduledAt, clock())) return "outside-slot";
  // A failed or ambiguous dispatch is not retried by this function. The
  // workflow itself serializes the shared cohort, inventory and delivery.
  const result = await call(fetcher, `${runPath}/dispatches`, token, "POST", { ref: "main", inputs: { timer_backup: "true", timer_slot: slot } });
  if (!result.ok) throw new Error(`Backup dispatch not confirmed (${result.status})`);
  return "dispatched";
}
