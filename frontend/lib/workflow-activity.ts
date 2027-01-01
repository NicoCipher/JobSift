/* Read-only projection of GitHub run/job metadata. Never a delivery receipt. */
export type ActivityState = "queued" | "running" | "complete" | "failed" | "stopped" | "skipped" | "waiting" | "unknown";
export const providerNames = {ashby:"Ashby",greenhouse:"Greenhouse",lever:"Lever",smartrecruiters:"SmartRecruiters",workday:"Workday",workable:"Workable",personio:"Personio",teamtailor:"Teamtailor",recruitee:"Recruitee",pinpoint:"Pinpoint",breezy:"Breezy HR",gem:"Gem"} as const;
export type ProviderName = keyof typeof providerNames;
export type ProviderBatchProgress = {provider:ProviderName;total:number;ended:number;failed:number;stopped:number;skipped:number;unknown:number};
export type ActivityStage = { key: string; state: ActivityState; reported?: { finished: number; total: number }; providers?: ProviderBatchProgress[] };
export type ActivityTrigger = "schedule" | "workflow_dispatch";
export type ActivityRun = { trigger: ActivityTrigger; number: number; state: ActivityState; startedAt: string; updatedAt: string; url: string; stages: ActivityStage[]; metadataComplete: boolean; mode: "ordinary" | "public-only" | "protected-search" | "registered-delivery" | "prepared-delivery" | "unknown" };
export type ScheduledHistory = { state: "reported"; number: number; createdAt: string; runState: ActivityState } |
  { state: "not_in_recent"; checkedRuns: number } | { state: "unavailable" };
export type ActivityLane = { state: "reported"; run: ActivityRun; scheduledHistory?: ScheduledHistory } | { state: "none" | "unavailable" };
export type ActivityFeed = { checkedAt: string; discovery: ActivityLane; inventory: ActivityLane; refreshAfterSeconds: number };

type RecordValue = Record<string, unknown>;
const record = (value: unknown): RecordValue | null => value !== null && typeof value === "object" && !Array.isArray(value) ? value as RecordValue : null;
const id = (value: unknown): value is number => typeof value === "number" && Number.isSafeInteger(value) && value > 0;
const stamp = (value: unknown): value is string => typeof value === "string" && value.length <= 40 && /^\d{4}-\d{2}-\d{2}T/.test(value) && Number.isFinite(Date.parse(value));
const running = new Set(["in_progress"]);
const queued = new Set(["queued", "waiting", "pending", "requested"]);
function stateOf(status: unknown, conclusion: unknown): ActivityState {
  if (typeof status !== "string") return "unknown";
  if (running.has(status)) return "running";
  if (queued.has(status)) return "queued";
  if (status !== "completed") return "unknown";
  if (conclusion === "success") return "complete";
  if (conclusion === "failure" || conclusion === "timed_out" || conclusion === "startup_failure") return "failed";
  if (conclusion === "skipped") return "skipped";
  if (conclusion === "cancelled" || conclusion === "stale" || conclusion === "action_required") return "stopped";
  return "unknown";
}

type RunIdentity = { trigger: ActivityTrigger; id: number; attempt: number; number: number; state: ActivityState; startedAt: string; updatedAt: string };
function parseRecentRuns(payload: unknown): { runs: RunIdentity[]; checkedRuns: number } | null {
  const body = record(payload);
  if (!body || !Array.isArray(body.workflow_runs) || body.workflow_runs.length > 5) return null;
  if (body.workflow_runs.length === 0 && body.total_count !== 0) return null;
  const runs: RunIdentity[] = [];
  const seen = new Set<number>();
  for (const value of body.workflow_runs) {
    const row = record(value);
    if (!row || !id(row.id) || !id(row.run_attempt) || !id(row.run_number) || seen.has(row.id) ||
      row.head_branch !== "main" || !stamp(row.created_at) || !stamp(row.updated_at)) return null;
    seen.add(row.id);
    if (row.event !== "schedule" && row.event !== "workflow_dispatch") continue;
    runs.push({ trigger: row.event, id: row.id, attempt: row.run_attempt, number: row.run_number, state: stateOf(row.status, row.conclusion), startedAt: row.created_at, updatedAt: row.updated_at });
  }
  runs.sort((a, b) => Date.parse(b.startedAt) - Date.parse(a.startedAt) || b.id - a.id);
  return { runs, checkedRuns: body.workflow_runs.length };
}

export function chooseRecentRun(payload: unknown): RunIdentity | "none" | null {
  const history = parseRecentRuns(payload);
  if (!history) return null;
  if (history.checkedRuns === 0) return "none";
  const { runs } = history;
  return runs.find(r => r.state === "running") ?? runs.find(r => r.state === "queued") ?? runs[0] ?? null;
}

// Only the recent metadata already fetched; never infer the scheduler state
// or a successful run from a manual request or from missing history.
export function scheduledRunInRecentHistory(payload: unknown): ScheduledHistory {
  const history = parseRecentRuns(payload);
  if (!history) return { state: "unavailable" };
  const latest = history.runs.find(run => run.trigger === "schedule");
  return latest ? { state: "reported", number: latest.number, createdAt: latest.startedAt, runState: latest.state } :
    { state: "not_in_recent", checkedRuns: history.checkedRuns };
}

function exactJob(jobs: RecordValue[], name: string): RecordValue | null {
  const matching = jobs.filter(job => job.name === name);
  return matching.length === 1 ? matching[0] : null;
}
function exactStep(job: RecordValue | null, name: string, fallback: ActivityState): ActivityState {
  if (!job) return fallback;
  const jobState = stateOf(job.status, job.conclusion);
  if (jobState === "skipped") return "skipped";
  if (!Array.isArray(job.steps)) return fallback;
  const matching = job.steps.map(record).filter(step => step?.name === name);
  if (matching.length !== 1) return matching.length > 1 ? "unknown" : jobState === "queued" || jobState === "running" ? "waiting" : fallback;
  return stateOf(matching[0]?.status, matching[0]?.conclusion);
}
function projectedJob(job: RecordValue | null, fallback: ActivityState) {
  return job ? stateOf(job.status, job.conclusion) : fallback;
}
const matrixCollect = /^collect \(([a-z0-9_-]+), (ashby|greenhouse|lever|smartrecruiters|workday|workable|personio|teamtailor|recruitee|pinpoint|breezy|gem)\)$/;
const terminal = new Set<ActivityState>(["complete","failed","stopped","skipped"]);
/** GitHub's created_at is the creation time, not a proven execution start.
 * Relative age is anchored to the last successful metadata read, not a live clock. */
export function terminalRunAge(run: ActivityRun, checkedAt: unknown): string | null {
  if (!terminal.has(run.state) || !stamp(checkedAt) || !stamp(run.startedAt) || !stamp(run.updatedAt)) return null;
  const created = Date.parse(run.startedAt);
  const updated = Date.parse(run.updatedAt);
  const checked = Date.parse(checkedAt);
  if (updated < created || checked < updated) return null;
  const minutes = Math.floor((checked - created) / 60_000);
  if (minutes < 1) return "less than a minute";
  if (minutes < 60) return minutes + (minutes === 1 ? " minute" : " minutes");
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return hours + (hours === 1 ? " hour" : " hours");
  const days = Math.floor(hours / 24);
  return days + (days === 1 ? " day" : " days");
}

function searchBatches(jobs: RecordValue[], fallback: ActivityState): ActivityStage {
  const rows = jobs.filter(job => typeof job.name === "string" && (job.name === "collect" || job.name.startsWith("collect (")));
  if (!rows.length) return { key: "search", state: fallback };
  const matrices = rows.map(job=>matrixCollect.exec(String(job.name)));
  const shardIds = matrices.filter(matrix=>matrix!==null).map(matrix=>matrix[1]);
  const invalidMatrix = rows.some((job,index)=>{
    if (job.name === "collect") return false;
    const matrix = matrices[index];
    if (!matrix) return true;
    const [shard,provider] = [matrix[1],matrix[2]];
    const suffix = shard.slice(provider.length+1);
    const ordinal = Number(suffix);
    return !/^\d{3,}$/.test(suffix) || !Number.isSafeInteger(ordinal) || ordinal < 0 ||
      shard !== `${provider}-${String(ordinal).padStart(3,"0")}`;
  });
  if (new Set(rows.map(job => job.name)).size !== rows.length || invalidMatrix || new Set(shardIds).size!==shardIds.length) return { key: "search", state: "unknown" };
  const statuses = rows.map((job,index) => {
    const matrix = matrices[index];
    const jobState = stateOf(job.status, job.conclusion);
    if (jobState === "skipped" || jobState === "failed" || jobState === "stopped" || jobState === "unknown") return {matrix,state:jobState};
    const step = Array.isArray(job.steps) ? job.steps.map(record).filter(s => typeof s?.name === "string" && (matrix ? s.name === `Collect ${matrix[1]}` : /^Collect [a-z0-9_-]+$/.test(s.name))) : [];
    if (step.length === 1) {
      const stepState = stateOf(step[0]?.status, step[0]?.conclusion);
      return {matrix,state:stepState === "complete" && jobState === "running" ? "running" as const : stepState};
    }
    return {matrix,state:step.length === 0 && ["queued", "running"].includes(stateOf(job.status, job.conclusion)) ? "waiting" as const : "unknown" as const};
  });
  const states = statuses.map(row=>row.state);
  const total = states.length;
  const finished = states.filter(s => terminal.has(s)).length;
  const state: ActivityState = states.includes("running") ? "running" : states.includes("failed") ? "failed" : states.includes("stopped") ? "stopped" : states.includes("unknown") ? "unknown" : states.includes("waiting") || states.includes("queued") ? "waiting" : states.every(s => s === "skipped") ? "skipped" : states.every(s => s === "complete") ? "complete" : "unknown";
  // Only exact named matrix jobs from the complete attempt can establish the
  // provider mix. Never treat an unlabelled collector as an absent provider.
  const groups = new Map<ProviderName,ProviderBatchProgress>();
  if (statuses.every(row=>row.matrix)) for (const row of statuses) {
    const provider = row.matrix![2] as ProviderName;
    const item = groups.get(provider) ?? {provider,total:0,ended:0,failed:0,stopped:0,skipped:0,unknown:0};
    item.total++;
    if (terminal.has(row.state)) item.ended++;
    if (row.state === "failed" || row.state === "stopped" || row.state === "skipped" || row.state === "unknown") item[row.state]++;
    groups.set(provider,item);
  }
  const providers = [...groups.values()].sort((a,b)=>providerNames[a.provider].localeCompare(providerNames[b.provider]));
  return { key: "search", state, ...(states.includes("unknown") ? {} : { reported: { finished, total } }), ...(providers.length ? {providers} : {}) };
}

const stageKeys = { discovery: ["discover"], inventory: ["plan", "search", "save", "deliver"] } as const;
export function projectActivity(kind: "discovery" | "inventory", run: RunIdentity, payload: unknown): ActivityRun {
  const fallback: ActivityState = run.state === "running" || run.state === "queued" ? "waiting" : "unknown";
  const body = record(payload);
  const jobs = body && Array.isArray(body.jobs) && body.jobs.length <= 100 && body.total_count === body.jobs.length ? body.jobs.map(record) : null;
  const complete = jobs !== null && jobs.every(job => job && id(job.id) && job.run_id === run.id && job.run_attempt === run.attempt && typeof job.name === "string") && new Set(jobs.map(job => job!.id)).size === jobs.length && new Set(jobs.map(job => job!.name)).size === jobs.length;
  const base = { trigger: run.trigger, number: run.number, state: run.state, startedAt: run.startedAt, updatedAt: run.updatedAt, url: `https://github.com/NicoCipher/JobSift/actions/runs/${run.id}/attempts/${run.attempt}`, metadataComplete: complete };
  if (!complete) return { ...base, mode: "unknown", stages: stageKeys[kind].map(key => ({key, state: "unknown"})) };
  const safeJobs = jobs as RecordValue[];
  if (kind === "discovery") {
    const primary = exactJob(safeJobs, "discover-and-admit");
    const publicJob = exactJob(safeJobs, "public-board-discovery");
    const publicOnly = publicJob && projectedJob(publicJob, fallback) !== "skipped" && (!primary || projectedJob(primary, fallback) === "skipped");
    return { ...base, mode: publicOnly ? "public-only" : primary ? "ordinary" : "unknown", stages: [{key:"discover", state: publicOnly ? exactStep(publicJob, "Discover public boards without database or index credentials", fallback) : exactStep(primary, "Discover and health-gate ATS targets", fallback)}] };
  }
  const plan = exactJob(safeJobs, "plan");
  const persist = exactJob(safeJobs, "persist-and-deliver");
  const stand = exactJob(safeJobs, "standing_source") ?? exactJob(safeJobs, "standing-source");
  const delivery = exactJob(safeJobs, "scheduled-delivery");
  const prepared = exactJob(safeJobs, "consume-prepared-auto-proof");
  const planStage = exactStep(plan,"Build rotating refresh cohort",fallback);
  const specials = [stand, delivery, prepared].filter(job => job && projectedJob(job, fallback) !== "skipped");
  // A successful plan can intentionally skip building a cohort and run the prepared-delivery path.
  const ordinary = plan && projectedJob(plan, fallback) !== "skipped" && planStage !== "skipped";
  const special = specials.length === 1 && (!ordinary || planStage === "unknown") ? specials[0] : null;
  if (specials.length > 1 || (ordinary && special === null && specials.some(job => ["running","complete","failed","stopped"].includes(projectedJob(job,fallback))))) {
    return { ...base,mode:"unknown",stages:stageKeys.inventory.map(key=>({key,state:"unknown"})) };
  }
  const mode = special === stand && special ? "protected-search" : special === delivery && special ? "registered-delivery" : special === prepared && special ? "prepared-delivery" : ordinary ? "ordinary" : "unknown";
  if (mode === "protected-search") return { ...base, mode, stages: [{key:"protected-search", state:exactStep(stand,"Run the one counted source-only hour (no Neon or Sheet)",fallback)}] };
  if (mode === "registered-delivery") return { ...base, mode, stages: [{key:"registered-delivery", state:exactStep(delivery,"Verify standing policy and run one counted registered delivery",fallback)}] };
  if (mode === "prepared-delivery") return { ...base, mode, stages: [{key:"prepared-delivery", state:exactStep(prepared,"Consume exact previously prepared automatic proof receipts",fallback)}] };
  return { ...base, mode, stages: [
    {key:"plan", state:exactStep(plan, "Build rotating refresh cohort", fallback)},
    searchBatches(safeJobs, fallback),
    {key:"save", state:exactStep(persist,"Persist shared inventory",fallback)},
    {key:"deliver", state:exactStep(persist,"Deliver to active client profiles",fallback)},
  ] };
}
