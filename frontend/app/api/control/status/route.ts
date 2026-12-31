import { projectReceiptReport, type ReceiptReport } from "@/lib/delivery-report";
import { NextRequest, NextResponse } from "next/server";
import { isOwner, ownerAuthConfigured, ownerApiGuard } from "../../../../lib/owner-auth";
import { issueOperatorCapability, operatorCapabilityKey } from "../../../../lib/operator-capability";
import { decryptProvisioningPayload } from "../../../../lib/provisioning-crypto";
import { issueSheetHandle } from "../../../../lib/sheet-handle";
import { readPinnedTargetedRegistration } from "../../../../lib/targeted-paused-registration-server";
import { standingSourceStatus } from "../../../../lib/standing-source-server";
import { readPinnedCanonicalProfile } from "../../../../lib/canonical-profile-display-server";

export const dynamic = "force-dynamic";

const owner = "NicoCipher";
const repo = "JobSift";
const workflows = {
  inventory: "refresh-live-inventory.yml",
  delivery: "client-delivery-control.yml",
  configure: "configure-client-delivery-profile.yml",
  provision: "operator-client-provision.yml",
} as const;

type GithubRun = {
  id: number;
  run_attempt?: number;
  display_title?: unknown;
  head_branch?: unknown;
  event: string;
  status: string;
  conclusion: string | null;
  created_at: string;
  updated_at: string;
  html_url: string;
  run_number: number;
  head_sha: string;
};

type GithubWorkflow = {
  id: number;
  name: string;
  state: string;
  html_url: string;
};

type GithubJob = {
  id: number;
  run_id?: number;
  run_attempt?: number;
  name: string;
  status: string;
  conclusion: string | null;
  steps?: Array<{ name: string; status: string; conclusion: string | null }>;
};

type WorkflowRun = {
  id: number;
  run_attempt: number | null;
  title_control_request_id: string | null;
  run_number: number;
  event: string;
  status: string;
  conclusion: string | null;
  created_at: string;
  updated_at: string;
  url: string;
  head_sha: string;
};

type FunnelSnapshot = {
  overall: Record<string, number>;
  age_buckets: Record<string, number>;
  delivery: Record<string, number>;
};

type PendingItem = {
  ordinal: number;
  title: string;
  company: string;
  link: string | null;
  platform: string;
};

type ProfileSnapshot = {
  action: string;
  profile_id: string;
  profile_status: string | null;
  delivery_mode: string | null;
  daily_quota: number | null;
  sheet_status: string | null;
  delivered_today: number | null;
  delivery_report: ReceiptReport | null;
  batch_id: string | null;
  batch_status: string | null;
  requested_quota: number | null;
  selected_count: number | null;
  shortfall: number | null;
  fresh_eligible_employers: number | null;
  match_eligible_postings: number | null;
  needs_review_postings: number | null;
  selection_eligible_postings: number | null;
  stale_posting_suppressed_groups: number | null;
  company_cap_suppressed_groups: number | null;
  preview_ciphertext: string | null;
  pending_items_truncated: boolean;
  recovery_required: boolean;
  client_funnel: FunnelSnapshot | null;
  operator_managed: boolean;
  private_labels: boolean;
  client_name: string | null;
  destination_name: string | null;
  sheet_ciphertext: string | null;
  control_capability: string | null;
};

type OperatorState = {
  schema_version: string;
  observed_at?: unknown;
  control_request_id?: unknown;
  profiles: unknown[];
  truncated: boolean;
};

function githubHeaders(token: string) {
  return {
    Accept: "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
    "User-Agent": "JobSift-operator-control",
    Authorization: `Bearer ${token}`,
  };
}

async function github<T>(path: string, token: string): Promise<T> {
  const response = await fetch(`https://api.github.com${path}`, {
    headers: githubHeaders(token),
    cache: "no-store",
    signal: AbortSignal.timeout(10000),
  });
  if (!response.ok) throw new Error("GitHub control status is unavailable.");
  return (await response.json()) as T;
}

async function githubText(path: string, token: string): Promise<string> {
  const response = await fetch(`https://api.github.com${path}`, {
    headers: githubHeaders(token),
    cache: "no-store",
    redirect: "follow",
    signal: AbortSignal.timeout(10000),
  });
  if (!response.ok) throw new Error("GitHub run details are unavailable.");
  return response.text();
}

function titleControlRequestId(workflow: string, run: GithubRun): string | null {
  if (run.event !== "workflow_dispatch" || run.head_branch !== "main" || typeof run.display_title !== "string") return null;
  const prefix = workflow === workflows.inventory ? "JobSift inventory control · "
    : workflow === workflows.delivery ? "JobSift client control · " : null;
  if (prefix === null || !run.display_title.startsWith(prefix)) return null;
  const value = run.display_title.slice(prefix.length);
  // A raw run title may contain arbitrary manual input. Never return or log it.
  const id = controlRequestId(value);
  return id !== null && value.toLowerCase() === id ? id : null;
}

async function workflowStatus(workflow: string, token: string) {
  const [definition, runs] = await Promise.all([
    github<GithubWorkflow>(
      `/repos/${owner}/${repo}/actions/workflows/${encodeURIComponent(workflow)}`,
      token,
    ),
    github<{ workflow_runs: GithubRun[] }>(
      `/repos/${owner}/${repo}/actions/workflows/${encodeURIComponent(workflow)}/runs?per_page=8`,
      token,
    ),
  ]);
  return {
    name: definition.name,
    state: definition.state,
    url: definition.html_url,
    runs: runs.workflow_runs.map((run) => workflowRun(workflow, run)),
  };
}

function workflowRun(workflow: string, run: GithubRun): WorkflowRun {
  return {
    id: run.id,
    run_attempt: validRunAttempt(run.run_attempt),
    title_control_request_id: titleControlRequestId(workflow, run),
    run_number: run.run_number,
    event: run.event,
    status: run.status,
    conclusion: run.conclusion,
    created_at: run.created_at,
    updated_at: run.updated_at,
    url: run.html_url,
    head_sha: run.head_sha,
  };
}

function integer(value: unknown): number | null {
  return Number.isInteger(value) ? (value as number) : null;
}

function textValue(value: unknown, max = 160): string | null {
  return typeof value === "string" && value.trim()
    ? value.trim().slice(0, max)
    : null;
}

function numericRecord(value: unknown, allowed: readonly string[]): Record<string, number> {
  if (!value || typeof value !== "object") return {};
  const source = value as Record<string, unknown>;
  return Object.fromEntries(
    allowed.flatMap((key) => {
      const parsed = integer(source[key]);
      return parsed === null ? [] : [[key, parsed]];
    }),
  );
}

function sanitizeFunnel(value: unknown): FunnelSnapshot | null {
  if (!value || typeof value !== "object") return null;
  const source = value as Record<string, unknown>;
  const overallSource =
    source.overall && typeof source.overall === "object"
      ? (source.overall as Record<string, unknown>)
      : {};
  return {
    overall: numericRecord(overallSource, [
      "retained_evaluated",
      "retained_confirmed_matches",
      "retained_needs_review_matches",
      "retained_rejected",
      "fresh_0_24h",
      "title_matched_0_24h",
      "target_market_survived_0_24h",
      "remote_survived_0_24h",
      "other_rules_survived_0_24h",
      "confirmed_matches_0_24h",
      "needs_review_matches_0_24h",
      "rejected_0_24h",
    ]),
    age_buckets: numericRecord(overallSource.match_age_buckets, [
      "age_0_24h",
      "age_24_48h",
      "age_48_72h",
      "age_over_72h",
      "unknown_age",
      "invalid_time",
    ]),
    delivery: numericRecord(source.delivery, [
      "historically_suppressed_groups",
      "previously_delivered_groups",
      "duplicate_postings_collapsed",
      "fresh_eligible_groups",
      "fresh_eligible_employers",
      "employer_cooldown_suppressed_groups",
      "stale_posting_suppressed_groups",
      "unknown_age_suppressed_groups",
      "invalid_time_suppressed_groups",
      "company_cap_suppressed_groups",
      "selected_count",
      "shortfall",
    ]),
  };
}

function validProfileId(value: unknown): value is string {
  return typeof value === "string" && /^[0-9a-f]{16}$/.test(value);
}

function validBatchId(value: unknown): value is string {
  return (
    typeof value === "string" &&
    /^[0-9a-f]{8}-[0-9a-f]{4}-5[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i.test(
      value,
    )
  );
}

function controlRequestId(value: unknown): string | null {
  return typeof value === "string" &&
    /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i.test(value)
    ? value.toLowerCase()
    : null;
}

function observedAt(value: unknown): string | null {
  if (typeof value !== "string" || !value.trim()) return null;
  const timestamp = Date.parse(value);
  return Number.isFinite(timestamp) ? new Date(timestamp).toISOString() : null;
}

function authoritativeProfile(value: unknown): ProfileSnapshot | null {
  if (!value || typeof value !== "object") return null;
  const source = value as Record<string, unknown>;
  if (!validProfileId(source.profile_id)) return null;
  const pending =
    source.pending_batch && typeof source.pending_batch === "object"
      ? (source.pending_batch as Record<string, unknown>)
      : null;
  const counts =
    pending?.counts && typeof pending.counts === "object"
      ? (pending.counts as Record<string, unknown>)
      : {};
  const batchId = validBatchId(pending?.batch_id) ? pending.batch_id : null;
  return {
    action: batchId
      ? pending?.recovery_required === true
        ? "reconciliation_required"
        : "awaiting_release"
      : "ready",
    profile_id: source.profile_id,
    profile_status: textValue(source.profile_status, 32),
    delivery_mode: textValue(source.delivery_mode, 32),
    daily_quota: integer(source.daily_quota),
    sheet_status: textValue(source.sheet_status, 32),
    delivered_today: integer(source.delivered_today),
    delivery_report: projectReceiptReport(source),
    batch_id: batchId,
    batch_status: textValue(pending?.status, 32),
    requested_quota: integer(pending?.requested_quota),
    selected_count: integer(pending?.selected_count),
    shortfall: integer(pending?.shortfall),
    fresh_eligible_employers: integer(counts.fresh_eligible_employers),
    match_eligible_postings: integer(counts.match_eligible_postings),
    needs_review_postings: integer(counts.needs_review_postings),
    selection_eligible_postings: integer(counts.selection_eligible_postings),
    stale_posting_suppressed_groups: integer(counts.stale_posting_suppressed_groups),
    company_cap_suppressed_groups: integer(counts.company_cap_suppressed_groups),
    preview_ciphertext: typeof pending?.preview_ciphertext === "string" &&
      pending.preview_ciphertext.length <= 1_000_000 ? pending.preview_ciphertext : null,
    pending_items_truncated: pending?.preview_truncated === true,
    recovery_required: pending?.recovery_required === true,
    client_funnel: null,
    operator_managed: source.operator_managed === true,
    private_labels: source.operator_managed === true && source.private_labels === true,
    client_name: textValue(source.client_name, 120),
    destination_name: textValue(source.destination_name, 120),
    sheet_ciphertext: textValue(source.sheet_ciphertext, 6000),
    control_capability: null,
  };
}

function privatePreview(profile: ProfileSnapshot, key: string): PendingItem[] {
  if (!key || !profile.batch_id || !profile.preview_ciphertext) return [];
  const payload = decryptProvisioningPayload(
    key, profile.preview_ciphertext,
    `jobsift-operator-preview-v1:${profile.profile_id}:${profile.batch_id}`,
  );
  if (!payload) return [];
  try {
    const parsed: unknown = JSON.parse(payload);
    if (!Array.isArray(parsed) || parsed.length > 50) return [];
    return parsed.flatMap((value): PendingItem[] => {
      if (!value || typeof value !== "object") return [];
      const item = value as Record<string, unknown>;
      const ordinal = integer(item.ordinal);
      if (ordinal === null || ordinal < 1) return [];
      const link = textValue(item.link, 2048);
      return [{
        ordinal,
        title: textValue(item.title, 240) ?? "Untitled job",
        company: textValue(item.company, 240) ?? "Company not reported",
        link: link && /^https?:\/\//i.test(link) ? link : null,
        platform: textValue(item.platform, 80) ?? "Source not reported",
      }];
    });
  } catch {
    return [];
  }
}

type AuthoritativeState = {
  observed_at: string | null;
  control_request_id: string | null;
  profiles: ProfileSnapshot[];
  truncated: boolean;
};

function parseAuthoritativeState(logs: string): AuthoritativeState | null {
  const ansi = /\u001b\[[0-9;]*m/g;
  const marker = "JOBSIFT_OPERATOR_STATE=";
  const lines = logs.replace(ansi, "").split("\n").reverse();
  for (const line of lines) {
    const start = line.indexOf(marker);
    if (start < 0) continue;
    try {
      const parsed = JSON.parse(line.slice(start + marker.length).trim()) as OperatorState;
      if (parsed.schema_version !== "operator-state-v1" || !Array.isArray(parsed.profiles)) {
        continue;
      }
      return {
        observed_at: observedAt(parsed.observed_at),
        control_request_id: controlRequestId(parsed.control_request_id),
        profiles: parsed.profiles.flatMap((value) => {
          const profile = authoritativeProfile(value);
          return profile ? [profile] : [];
        }),
        truncated: parsed.truncated === true,
      };
    } catch {
      continue;
    }
  }
  return null;
}

function parseEvaluationProfiles(logs: string): Map<string, FunnelSnapshot> {
  const ansi = /\u001b\[[0-9;]*m/g;
  const lines = logs.replace(ansi, "").split("\n").reverse();
  for (const line of lines) {
    const marker = '{"profiles":';
    const start = line.indexOf(marker);
    if (start < 0) continue;
    const candidate = line.slice(start).trim();
    const end = candidate.lastIndexOf("}");
    if (end < 0) continue;
    try {
      const parsed = JSON.parse(candidate.slice(0, end + 1)) as { profiles?: unknown[] };
      if (!Array.isArray(parsed.profiles)) continue;
      const funnels = new Map<string, FunnelSnapshot>();
      for (const value of parsed.profiles) {
        if (!value || typeof value !== "object") continue;
        const source = value as Record<string, unknown>;
        if (!validProfileId(source.profile_id)) continue;
        const funnel = sanitizeFunnel(source.client_funnel);
        if (funnel) funnels.set(source.profile_id, funnel);
      }
      if (funnels.size) return funnels;
    } catch {
      continue;
    }
  }
  return new Map();
}

type SnapshotCandidate = {
  kind: "inventory" | "delivery" | "configure" | "provision";
  run: WorkflowRun;
  jobName: "operator-snapshot" | "control" | "configure" | "provision";
};

// The ordinary recent-run display remains eight entries. An explicit UUID can
// require an older exact command; inspect only bounded workflow-dispatch/main
// metadata, not unrelated worker logs. A UUID alone contains no trustworthy
// dispatch time. Search the last fourteen server-clock days, requiring a full
// catalogue for that explicit window. Uniqueness is scoped to that window,
// not lifetime history; older requests or incomplete results remain uncertain.
const CONTROL_HISTORY_LIMIT = 32;
const CONTROL_HISTORY_DAYS = 14;

function githubUtcTime(value: unknown): number | null {
  if (typeof value !== "string" || !/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{3})?Z$/.test(value)) return null;
  const timestamp = Date.parse(value);
  if (!Number.isFinite(timestamp)) return null;
  const canonical = new Date(timestamp).toISOString();
  return value === canonical || value === canonical.replace(".000Z", "Z") ? timestamp : null;
}
type ControlTraceLookup = "recent" | "bounded_match" | "bounded_not_found"
  | "bounded_window_exhausted" | "ambiguous" | "metadata_unavailable";

async function lookupOlderControlRequest(
  requestedId: string, token: string,
): Promise<{ status: ControlTraceLookup; matches: SnapshotCandidate[] }> {
  const scopes = [
    { workflow: workflows.inventory, kind: "inventory" as const, jobName: "operator-snapshot" as const },
    { workflow: workflows.delivery, kind: "delivery" as const, jobName: "control" as const },
  ];
  try {
    const windowEnd = Math.floor(Date.now() / 1000) * 1000;
    const windowStart = windowEnd - CONTROL_HISTORY_DAYS * 24 * 60 * 60 * 1000;
    const seconds = (timestamp: number) => new Date(timestamp).toISOString().replace(".000Z", "Z");
    const created = encodeURIComponent(`${seconds(windowStart)}..${seconds(windowEnd)}`);
    const pages = await Promise.all(scopes.map(async (scope) => ({
      scope,
      page: await github<{ total_count: number; workflow_runs: GithubRun[] }>(
        `/repos/${owner}/${repo}/actions/workflows/${encodeURIComponent(scope.workflow)}/runs?event=workflow_dispatch&branch=main&per_page=${CONTROL_HISTORY_LIMIT}&created=${created}`,
        token,
      ),
    })));
    const matches: SnapshotCandidate[] = [];
    let incomplete = false;
    const seenRunIds = new Set<number>();
    for (const { scope, page } of pages) {
      if (!Array.isArray(page.workflow_runs) || page.workflow_runs.length > CONTROL_HISTORY_LIMIT
          || !Number.isSafeInteger(page.total_count) || page.total_count < page.workflow_runs.length) {
        return { status: "metadata_unavailable", matches: [] };
      }
      incomplete ||= page.total_count !== page.workflow_runs.length;
      for (const run of page.workflow_runs) {
        const createdAt = githubUtcTime(run.created_at);
        const updatedAt = githubUtcTime(run.updated_at);
        if (createdAt === null || createdAt < windowStart || createdAt > windowEnd
            || updatedAt === null || updatedAt < createdAt
            || run.head_branch !== "main" || run.event !== "workflow_dispatch"
            || typeof run.display_title !== "string"
            || !Number.isSafeInteger(run.id) || run.id < 1 || seenRunIds.has(run.id)
            || !Number.isSafeInteger(run.run_number) || run.run_number < 1
            || validRunAttempt(run.run_attempt) === null
            || !["queued", "waiting", "pending", "in_progress", "requested", "completed"].includes(run.status)
            || ![null, "success", "failure", "cancelled", "timed_out", "skipped", "neutral", "action_required", "stale", "startup_failure"].includes(run.conclusion)
            || (run.status === "completed") !== (run.conclusion !== null)) {
          return { status: "metadata_unavailable", matches: [] };
        }
        seenRunIds.add(run.id);
        if (titleControlRequestId(scope.workflow, run) === requestedId) {
          matches.push({ kind: scope.kind, jobName: scope.jobName, run: workflowRun(scope.workflow, run) });
        }
      }
    }
    if (matches.length > 1) return { status: "ambiguous", matches: [] };
    if (incomplete) return { status: "bounded_window_exhausted", matches: [] };
    if (!matches.length) return { status: "bounded_not_found", matches: [] };
    return { status: "bounded_match", matches };
  } catch {
    return { status: "metadata_unavailable", matches: [] };
  }
}

type TerminalEvidence = {
  code: "INVENTORY_PLAN_FAILED" | "INVENTORY_NO_WORK" | "DELIVERY_CONTROL_SETUP_FAILED"
    | "DELIVERY_CONTROL_FAILED" | "CONTROL_RESULT_UNCONFIRMED" | "CONTROL_RESULT_VERIFIED";
  stage: "inventory_plan" | "worker_setup" | "worker_execution" | "operator_snapshot";
  no_effect: boolean;
};

type SnapshotEvidence = (
  | { state: "legacy" }
  | { state: "incomplete"; reason: string }
  | { state: "complete"; snapshot: AuthoritativeState }
) & { terminal?: TerminalEvidence };

function terminalEvidence(candidate: SnapshotCandidate, jobs: GithubJob[], totalCount: unknown): TerminalEvidence | undefined {
  const run = candidate.run;
  // Only results from an exact, completed attempt can establish that no
  // collection/delivery was launched. A missing attempt remains uncertain.
  if (run.status !== "completed" || validRunAttempt(run.run_attempt) === null) return undefined;
  // The exact attempt can show a stage, but only a complete, unique first
  // attempt catalogue proves this UUID never launched later work.
  const ids = new Set(jobs.map((job) => job.id));
  // An incomplete page can still contain exact stage evidence. But explicit
  // identity conflicts invalidate the stage itself, not merely no-effect.
  const relevantNames = candidate.kind === "inventory"
    ? ["plan", "persist-and-deliver", "operator-snapshot"]
    : candidate.kind === "delivery" ? ["control"] : [];
  const conflictingJobIdentity = ids.size !== jobs.length
    || jobs.some((job) => !Number.isSafeInteger(job.id) || job.id <= 0
      || (job.run_id !== undefined && job.run_id !== run.id)
      || (job.run_attempt !== undefined && job.run_attempt !== run.run_attempt))
    || relevantNames.some((name) => jobs.filter((job) => job.name === name).length > 1);
  if (relevantNames.length && conflictingJobIdentity) {
    return { code: "CONTROL_RESULT_UNCONFIRMED", stage: "operator_snapshot", no_effect: false };
  }
  const completeFirstAttempt = run.run_attempt === 1 && Number.isSafeInteger(totalCount)
    && totalCount === jobs.length && jobs.length <= 100 && ids.size === jobs.length
    && jobs.every((job) => Number.isSafeInteger(job.id) && job.id > 0
      && job.run_id === run.id && job.run_attempt === run.run_attempt
      && typeof job.name === "string" && job.status === "completed"
      && typeof job.conclusion === "string");
  const failed = ["failure", "timed_out", "cancelled"].includes(run.conclusion ?? "");
  const unique = (name: string) => {
    const matches = jobs.filter((item) => item.name === name);
    return matches.length === 1 ? matches[0] : null;
  };
  const skipped = (job: GithubJob | null) =>
    job !== null && job.status === "completed" && job.conclusion === "skipped";
  if (candidate.kind === "inventory") {
    const plan = unique("plan");
    const persist = unique("persist-and-deliver");
    const snapshot = unique("operator-snapshot");
    const collects = jobs.filter((item) => /^collect(?:$| \()/.test(item.name));
    const noneCollected = collects.every(skipped);
    if (failed && plan?.status === "completed"
        && ["failure", "timed_out", "cancelled"].includes(plan.conclusion ?? "")) {
      return { code: "INVENTORY_PLAN_FAILED", stage: "inventory_plan",
        no_effect: completeFirstAttempt && noneCollected && skipped(persist) && skipped(snapshot) };
    }
    if (run.conclusion === "success" && plan?.status === "completed" && plan.conclusion === "success"
        && noneCollected && skipped(persist) && skipped(snapshot)) {
      return { code: "INVENTORY_NO_WORK", stage: "inventory_plan", no_effect: completeFirstAttempt };
    }
  } else if (candidate.kind === "delivery" && failed) {
    const control = unique("control");
    const steps = control?.steps;
    if (control?.status === "completed" && Array.isArray(steps)) {
      const applies = steps.filter((item) => item.name === "Apply control");
      if (applies.length === 1 && applies[0].status === "completed") {
        const apply = applies[0];
        const setupFailed = steps.some((item) =>
          ["Set up job", "Install JobSift", "Validate persistent runtime", "Configure Google credentials"].includes(item.name)
          && item.status === "completed" && ["failure", "timed_out", "cancelled"].includes(item.conclusion ?? ""));
        if (apply.conclusion === "skipped" && setupFailed) {
          return { code: "DELIVERY_CONTROL_SETUP_FAILED", stage: "worker_setup", no_effect: completeFirstAttempt };
        }
        if (["failure", "timed_out", "cancelled"].includes(apply.conclusion ?? "")) {
          return { code: "DELIVERY_CONTROL_FAILED", stage: "worker_execution", no_effect: false };
        }
      }
    }
  }
  return undefined;
}

const snapshotEvidenceCache = new Map<string, SnapshotEvidence>();
const funnelCache = new Map<string, Map<string, FunnelSnapshot>>();
const MAX_RUN_CACHE_ENTRIES = 64;

function validRunAttempt(value: unknown): number | null {
  return typeof value === "number" && Number.isSafeInteger(value) && value > 0 ? value : null;
}

function runJobsPath(run: WorkflowRun): string {
  // A GitHub rerun retains the run ID. Read only the enumerated attempt,
  // not whichever attempt happens to be latest when this request reaches GitHub.
  const attempt = validRunAttempt(run.run_attempt);
  const prefix = `/repos/${owner}/${repo}/actions/runs/${run.id}`;
  return `${prefix}${attempt === null ? "" : `/attempts/${attempt}`}/jobs?per_page=100`;
}

function attemptRunUrl(run: WorkflowRun): string {
  const attempt = validRunAttempt(run.run_attempt);
  return attempt !== null && Number.isSafeInteger(run.id) && run.id > 0
    ? `https://github.com/${owner}/${repo}/actions/runs/${run.id}/attempts/${attempt}`
    : run.url;
}

function runEvidenceKey(run: WorkflowRun): string | null {
  const attempt = validRunAttempt(run.run_attempt);
  if (attempt === null || !Number.isFinite(Date.parse(run.updated_at))) return null;
  return `${run.id}:${attempt}:${run.updated_at}`;
}

function rememberRunCache<T>(cache: Map<string, T>, key: string | null, value: T) {
  if (key === null) return value;
  cache.set(key, value);
  while (cache.size > MAX_RUN_CACHE_ENTRIES) {
    const oldest = cache.keys().next().value;
    if (oldest === undefined) break;
    cache.delete(oldest);
  }
  return value;
}

async function snapshotEvidenceForRun(
  candidate: SnapshotCandidate,
  token: string,
): Promise<SnapshotEvidence> {
  const key = runEvidenceKey(candidate.run);
  if (candidate.run.status === "completed" && key !== null) {
    const cached = snapshotEvidenceCache.get(key);
    if (cached) return cached;
  }

  try {
    const jobs = await github<{ jobs: GithubJob[]; total_count?: number }>(
      runJobsPath(candidate.run),
      token,
    );
    const terminal = terminalEvidence(candidate, jobs.jobs, jobs.total_count);
    const matchingJobs = jobs.jobs.filter((value) => value.name === candidate.jobName);
    const job = matchingJobs[0];
    // Explicitly conflicting job ownership or duplicate job identity must
    // never turn this exact attempt lookup into a foreign log read.
    if (matchingJobs.length > 1 || (job && (
      !Number.isSafeInteger(job.id) || job.id <= 0
      || jobs.jobs.filter((value) => value.id === job.id).length !== 1
      || (job.run_id !== undefined && job.run_id !== candidate.run.id)
      || (job.run_attempt !== undefined && job.run_attempt !== candidate.run.run_attempt)
    ))) return { state: "incomplete", reason: "Latest operator state job identity is ambiguous.", terminal };
    if (!job || (job.status === "completed" && job.conclusion === "skipped")) {
      const result: SnapshotEvidence = { state: "legacy", terminal };
      return candidate.run.status === "completed"
        ? rememberRunCache(snapshotEvidenceCache, key, result)
        : result;
    }
    if (job.status !== "completed") {
      return {
        state: "incomplete",
        reason: "Latest operator state update is still running.",
        terminal,
      };
    }
    try {
      const logs = await githubText(
        `/repos/${owner}/${repo}/actions/jobs/${job.id}/logs`,
        token,
      );
      const snapshot = parseAuthoritativeState(logs);
      if (!snapshot?.observed_at) {
        return {
          state: "incomplete",
          reason: "Latest operator state snapshot is malformed or missing its observation time.",
          terminal,
        };
      }
      const result: SnapshotEvidence = { state: "complete", snapshot, terminal };
      return candidate.run.status === "completed"
        ? rememberRunCache(snapshotEvidenceCache, key, result)
        : result;
    } catch {
      return {
        state: "incomplete",
        reason: "Latest operator state could not be read safely.",
        terminal,
      };
    }
  } catch {
    return {
      state: "incomplete",
      reason: "Latest operator state could not be verified safely.",
    };
  }
}

async function latestEvaluationFunnels(inventoryRuns: WorkflowRun[], token: string) {
  for (const run of inventoryRuns) {
    if (run.status !== "completed") continue;
    const key = runEvidenceKey(run);
    const cached = key === null ? undefined : funnelCache.get(key);
    if (cached) {
      if (cached.size) return cached;
      continue;
    }
    try {
      const jobs = await github<{ jobs: GithubJob[] }>(
        runJobsPath(run),
        token,
      );
      const persist = jobs.jobs.find((value) => value.name === "persist-and-deliver");
      if (!persist || persist.conclusion !== "success") {
        rememberRunCache(funnelCache, key, new Map());
        continue;
      }
      const logs = await githubText(
        `/repos/${owner}/${repo}/actions/jobs/${persist.id}/logs`,
        token,
      );
      const funnels = parseEvaluationProfiles(logs);
      rememberRunCache(funnelCache, key, funnels);
      if (funnels.size) return funnels;
    } catch {
      continue;
    }
  }
  return new Map<string, FunnelSnapshot>();
}

async function inProgressRunCanChangeState(
  candidate: SnapshotCandidate,
  token: string,
) {
  if (candidate.kind !== "inventory") return true;
  if (candidate.run.status === "queued") return false;
  try {
    const jobs = await github<{ jobs: GithubJob[] }>(
      runJobsPath(candidate.run),
      token,
    );
    const mutation = jobs.jobs.find((value) => value.name === "persist-and-deliver");
    if (!mutation) return false;
    if (mutation.status === "completed") {
      return mutation.conclusion !== "skipped";
    }
    return ["queued", "waiting", "pending", "in_progress"].includes(mutation.status);
  } catch {
    return true;
  }
}

async function latestOperatorSnapshot(
  inventoryRuns: WorkflowRun[],
  deliveryRuns: WorkflowRun[],
  configureRuns: WorkflowRun[],
  provisionRuns: WorkflowRun[],
  token: string,
  requestedControlRequestId: string | null,
) {
  const groups = [
    {
      kind: "inventory" as const,
      runs: inventoryRuns,
      jobName: "operator-snapshot" as const,
    },
    {
      kind: "delivery" as const,
      runs: deliveryRuns,
      jobName: "control" as const,
    },
    {
      kind: "configure" as const,
      runs: configureRuns,
      jobName: "configure" as const,
    },
    {
      kind: "provision" as const,
      runs: provisionRuns,
      jobName: "provision" as const,
    },
  ];

  const activeStateChanges: SnapshotCandidate[] = [];
  for (const group of groups) {
    for (const run of group.runs.filter((value) => value.status !== "completed")) {
      const candidate: SnapshotCandidate = {
        kind: group.kind,
        run,
        jobName: group.jobName,
      };
      if (await inProgressRunCanChangeState(candidate, token)) {
        activeStateChanges.push(candidate);
      }
    }
  }

  const primaryCandidates = groups.flatMap((group): SnapshotCandidate[] => {
    const run = group.runs.find((value) => value.status === "completed");
    return run
      ? [{ kind: group.kind, run, jobName: group.jobName }]
      : [];
  });

  const unreadableCompleted: SnapshotCandidate[] = [];
  const snapshots: Array<{
    candidate: SnapshotCandidate;
    observedAt: string;
    controlRequestId: string | null;
    profiles: ProfileSnapshot[];
    truncated: boolean;
  }> = [];

  const requestEvidence = new Map<string, Promise<SnapshotEvidence>>();
  function readEvidence(candidate: SnapshotCandidate) {
    // The older metadata lookup can observe a newer attempt of the same run.
    // Never attach a recent snapshot's earlier attempt to that exact request.
    const key = runEvidenceKey(candidate.run) ?? `${candidate.run.id}:legacy:${candidate.run.updated_at}`;
    let evidence = requestEvidence.get(key);
    if (!evidence) {
      evidence = snapshotEvidenceForRun(candidate, token);
      requestEvidence.set(key, evidence);
    }
    return evidence;
  }
  async function parsedSnapshot(candidate: SnapshotCandidate) {
    const evidence = await readEvidence(candidate);
    if (evidence.state !== "complete") return null;
    return {
      candidate,
      observedAt: evidence.snapshot.observed_at as string,
      controlRequestId: evidence.snapshot.control_request_id,
      profiles: evidence.snapshot.profiles,
      truncated: evidence.snapshot.truncated,
    };
  }

  for (const candidate of primaryCandidates) {
    const parsed = await parsedSnapshot(candidate);
    if (parsed) {
      snapshots.push(parsed);
    } else {
      unreadableCompleted.push(candidate);
    }
  }

  snapshots.sort((left, right) => {
    const byObservation = Date.parse(right.observedAt) - Date.parse(left.observedAt);
    if (byObservation !== 0) return byObservation;
    return right.candidate.run.id - left.candidate.run.id;
  });

  const chosenSnapshot = snapshots[0] ?? null;
  const chosenObservedTime = chosenSnapshot
    ? Date.parse(chosenSnapshot.observedAt)
    : Number.NEGATIVE_INFINITY;

  const unsafeUnreadable = unreadableCompleted.find(
    (candidate) => Date.parse(candidate.run.updated_at) > chosenObservedTime,
  );

  activeStateChanges.sort(
    (left, right) =>
      Date.parse(right.run.created_at) - Date.parse(left.run.created_at),
  );
  const chosen =
    activeStateChanges[0] ?? unsafeUnreadable ?? chosenSnapshot?.candidate ?? null;

  let profiles = chosenSnapshot?.profiles ?? [];
  const truncated = chosenSnapshot?.truncated ?? false;
  const complete =
    chosenSnapshot !== null &&
    activeStateChanges.length === 0 &&
    unsafeUnreadable === undefined;

  let stateError: string | null = null;
  if (activeStateChanges.length) {
    stateError =
      "A JobSift operation is still changing client state. Controls stay locked until its authoritative snapshot completes.";
  } else if (unsafeUnreadable) {
    stateError =
      "A newer JobSift state update could not be verified safely. Controls stay locked until a later authoritative snapshot is available.";
  } else if (!chosenSnapshot) {
    stateError = "No authoritative JobSift operator state has been reported yet.";
  }

  let requestedSnapshot = requestedControlRequestId
    ? snapshots.find(
        (snapshot) => snapshot.controlRequestId === requestedControlRequestId,
      ) ?? null
    : null;

  let titleMatches = requestedControlRequestId ? groups.flatMap((group) =>
    group.runs.filter((run) => run.title_control_request_id === requestedControlRequestId)
      .map((run): SnapshotCandidate => ({ kind: group.kind, run, jobName: group.jobName }))
  ) : [];
  let controlTraceLookup: ControlTraceLookup | null = null;
  if (requestedControlRequestId) {
    if (titleMatches.length > 1) {
      controlTraceLookup = "ambiguous";
    } else if (titleMatches.length === 1 && titleMatches[0].run.status !== "completed" && !requestedSnapshot) {
      // Pending-only display cannot clear a request or assert terminal proof.
      controlTraceLookup = "recent";
    } else {
      const recent = titleMatches[0];
      const catalog = await lookupOlderControlRequest(requestedControlRequestId, token);
      controlTraceLookup = catalog.status;
      titleMatches = catalog.matches;
      if (recent && titleMatches.length === 1
          && (recent.kind !== titleMatches[0].kind || recent.run.id !== titleMatches[0].run.id
              || recent.run.run_attempt !== titleMatches[0].run.run_attempt
              || recent.run.updated_at !== titleMatches[0].run.updated_at
              || recent.run.status !== titleMatches[0].run.status
              || recent.run.conclusion !== titleMatches[0].run.conclusion)) {
        controlTraceLookup = "metadata_unavailable";
        titleMatches = [];
      }
    }
  }
  // Duplicate dispatches of the same ID are ambiguous; do not infer a
  // no-effect result or release any request hold from one of those runs.
  const matched = titleMatches.length === 1 ? titleMatches[0] : null;
  if (complete && requestedControlRequestId && matched?.run.status === "completed"
      && !requestedSnapshot && validRunAttempt(matched.run.run_attempt) !== null) {
    const parsed = await parsedSnapshot(matched);
    if (parsed?.controlRequestId === requestedControlRequestId) requestedSnapshot = parsed;
  }
  let controlTrace = null;
  if (matched && requestedControlRequestId) {
    const run = matched.run;
    const evidence = run.status === "completed" ? await readEvidence(matched) : null;
    const terminal: TerminalEvidence | null = run.status === "completed"
      ? evidence?.terminal ?? {
          code: evidence?.state === "complete" && evidence.snapshot.control_request_id === requestedControlRequestId
            ? "CONTROL_RESULT_VERIFIED" : "CONTROL_RESULT_UNCONFIRMED",
          stage: "operator_snapshot", no_effect: false,
        }
      : null;
    controlTrace = {
      control_request_id: requestedControlRequestId,
      run_id: run.id, run_attempt: run.run_attempt, run_number: run.run_number,
      url: attemptRunUrl(run), status: run.status, conclusion: run.conclusion,
      ...terminal,
    };
  }

  const confirmedControlRequestId =
    controlTraceLookup === "bounded_match" && matched !== null &&
    controlTrace?.code !== "CONTROL_RESULT_UNCONFIRMED" &&
    complete &&
    requestedControlRequestId &&
    requestedSnapshot &&
    (matched.run.id === requestedSnapshot.candidate.run.id
      && matched.run.run_attempt === requestedSnapshot.candidate.run.run_attempt
      && matched.run.updated_at === requestedSnapshot.candidate.run.updated_at) &&
    Date.parse(requestedSnapshot.observedAt) <= chosenObservedTime
      ? requestedControlRequestId
      : null;

  // Correlation must carry the matched workflow's own outcome. The general
  // "run" field below is the newest chosen run, which may be unrelated.
  // This reuses the snapshot candidate already loaded above; no extra reads.
  const confirmedRun =
    confirmedControlRequestId && requestedSnapshot
      ? {
          status: requestedSnapshot.candidate.run.status,
          conclusion: requestedSnapshot.candidate.run.conclusion,
          run_number: requestedSnapshot.candidate.run.run_number,
          run_attempt: requestedSnapshot.candidate.run.run_attempt,
          url: attemptRunUrl(requestedSnapshot.candidate.run),
        }
      : null;

  if (complete) {
    const funnels = await latestEvaluationFunnels(inventoryRuns, token);
    profiles = profiles.map((profile) => ({
      ...profile,
      client_funnel: funnels.get(profile.profile_id) ?? null,
    }));
  }

  const run = chosen
    ? {
        id: chosen.run.id,
        run_number: chosen.run.run_number,
        status: chosen.run.status,
        conclusion: chosen.run.conclusion,
        created_at: chosen.run.created_at,
        updated_at: chosen.run.updated_at,
        run_attempt: chosen.run.run_attempt,
        url: attemptRunUrl(chosen.run),
        kind: chosen.kind,
      }
    : null;

  return {
    run,
    profiles,
    truncated,
    complete,
    observed_at: chosenSnapshot?.observedAt ?? null,
    control_request_id: chosenSnapshot?.controlRequestId ?? null,
    confirmed_control_request_id: confirmedControlRequestId,
    confirmed_run: confirmedRun,
    control_trace: controlTrace,
    ...(controlTraceLookup ? { control_trace_lookup: controlTraceLookup } : {}),
    state_error: stateError,
  };
}

export async function GET(request: NextRequest) {
  const ownerDenied = ownerApiGuard(request);
  if (ownerDenied) return ownerDenied;
  const requestedControlRequestIdRaw = request.nextUrl.searchParams.get("control_request_id");
  const requestedControlRequestId = requestedControlRequestIdRaw
    ? controlRequestId(requestedControlRequestIdRaw)
    : null;
  if (requestedControlRequestIdRaw && !requestedControlRequestId) {
    return NextResponse.json(
      {
        error: {
          code: "VALIDATION_ERROR",
          message: "Invalid control request correlation ID.",
        },
      },
      { status: 400, headers: { "Cache-Control": "no-store" } },
    );
  }

  const token = process.env.JOBSIFT_GITHUB_TOKEN?.trim() ?? "";
  const canonicalPin = process.env.JOBSIFT_CANONICAL_PROFILE_DISPLAY_PIN ?? "";
  if (!token) {
    const unavailable = (name: string, workflow: string) => ({
      name,
      state: "unavailable",
      url: `https://github.com/${owner}/${repo}/actions/workflows/${workflow}`,
      runs: [],
    });
    return NextResponse.json(
      {
        data: {
          control_ready: false,
          source_runtime: { ready: false, request: null },
          ...(canonicalPin.trim() ? { canonical_display_only: true } : {}),
          inventory: unavailable("Refresh Live Job Inventory", workflows.inventory),
          delivery: unavailable("Client Delivery Control", workflows.delivery),
          operator_snapshot: {
            run: null,
            profiles: [],
            truncated: false,
            complete: false,
            observed_at: null,
            control_request_id: null,
            confirmed_control_request_id: null,
            confirmed_run: null,
            control_trace: null,
            ...(requestedControlRequestId ? { control_trace_lookup: "metadata_unavailable" } : {}),
            state_error: "Production operator state is unavailable.",
          },
        },
      },
      { headers: { "Cache-Control": "no-store" } },
    );
  }

  const sourceRuntime = ownerAuthConfigured() && isOwner(request)
    ? await standingSourceStatus(token, requestedControlRequestId) : { ready: false, request: null };
  if (canonicalPin.trim()) {
    const authenticatedOwner = ownerAuthConfigured() && isOwner(request);
    const provisioningKey = process.env.JOBSIFT_PROVISIONING_KEY?.trim() ?? "";
    const targetPin = process.env.JOBSIFT_TARGETED_PAUSED_REGISTRATION_PIN ?? "";
    const [display, pinnedRegistration] = authenticatedOwner ? await Promise.all([
      readPinnedCanonicalProfile({ rawPin: canonicalPin, githubToken: token, provisioningKey, fetcher: fetch }),
      targetPin.trim() ? readPinnedTargetedRegistration({ rawPin: targetPin, githubToken: token, provisioningKey, fetcher: fetch }) : Promise.resolve(null),
    ]) : [null, null];
    // A separately pinned historical registration is not the canonical catalogue.
    // Never show a duplicate or imply current state from either stored proof.
    const registration = pinnedRegistration && pinnedRegistration.receipt.profile.profile_id !== display?.profile.profile_id
      ? { ...pinnedRegistration.receipt, observed_at: pinnedRegistration.confirmedRunUpdatedAt }
      : null;
    const unavailable = (name: string, workflow: string) => ({
      name, state: "unverified", url: `https://github.com/${owner}/${repo}/actions/workflows/${workflow}`, runs: [],
    });
    // Independently pinned display-only evidence is never a catalogue.
    // Do not read ordinary worker snapshots or grant controls in this mode.
    return NextResponse.json({ data: {
      control_ready: false, canonical_display_only: true, source_runtime: sourceRuntime,
      inventory: unavailable("Refresh Live Job Inventory", workflows.inventory),
      delivery: unavailable("Client Delivery Control", workflows.delivery),
      ...(display ? { canonical_profile_display: display } : {}),
      ...(registration ? { targeted_paused_registration: registration } : {}),
      operator_snapshot: {
        run: null, profiles: [], complete: false, truncated: true, observed_at: null,
        control_request_id: null, confirmed_control_request_id: null, confirmed_run: null, control_trace: null,
        state_error: display || registration ? "Stored client evidence is available. The full catalogue and live controls are not confirmed."
          : "Stored client evidence is unavailable. Controls stay locked.",
      },
    } }, { headers: { "Cache-Control": "no-store" } });
  }

  try {
    const [inventory, delivery, configure, provision] = await Promise.all([
      workflowStatus(workflows.inventory, token),
      workflowStatus(workflows.delivery, token),
      workflowStatus(workflows.configure, token),
      workflowStatus(workflows.provision, token),
    ]);
    const operatorSnapshot = await latestOperatorSnapshot(
      inventory.runs,
      delivery.runs,
      configure.runs,
      provision.runs,
      token,
      requestedControlRequestId,
    );
    const provisioningKey = process.env.JOBSIFT_PROVISIONING_KEY?.trim() ?? "";
    const rawPin = process.env.JOBSIFT_TARGETED_PAUSED_REGISTRATION_PIN ?? "";
    const targetConfigured = rawPin.trim().length > 0;
    const pinnedTarget = ownerAuthConfigured() && isOwner(request)
      ? await readPinnedTargetedRegistration({
        rawPin,
        githubToken: token, provisioningKey, fetcher: fetch,
      }) : null;
    // Decode private labels and exact sheet identity before deciding whether
    // a subsequent catalogue can supersede an independently confirmed receipt.
    const decodedProfiles = operatorSnapshot.profiles.map((profile) => {
      const { sheet_ciphertext: sheetCiphertext, preview_ciphertext: _preview, ...safeProfile } = profile;
      const pendingItems = privatePreview(profile, provisioningKey);
      void _preview;
      let sheetUrl: string | null = null;
      let sheetBinding: string | null = null;
      // Older successful snapshots may carry public labels. Preserve their
      // compatibility; new snapshots put both names in the private envelope.
      let clientName = profile.private_labels ? null : profile.client_name;
      let destinationName = profile.private_labels ? null : profile.destination_name;
      if (profile.operator_managed && provisioningKey && sheetCiphertext) {
        const plaintext = decryptProvisioningPayload(
          provisioningKey,
          sheetCiphertext,
        );
        if (plaintext) {
          try {
            const parsed = JSON.parse(plaintext) as Record<string, unknown>;
            const profileId =
              typeof parsed.profile_id === "string"
                ? parsed.profile_id.trim().toLowerCase()
                : "";
            const candidate =
              typeof parsed.sheet_url === "string"
                ? parsed.sheet_url.trim()
                : "";
            if (
              profileId === profile.profile_id &&
              /^https:\/\/docs\.google\.com\/spreadsheets\//i.test(candidate)
            ) {
              sheetUrl = candidate;
              if (Object.hasOwn(parsed, "client_name") || Object.hasOwn(parsed, "destination_name")) {
                // New label pairs are all-or-nothing and owner-only, even
                // when the development API does not require owner login.
                clientName = null;
                destinationName = null;
                if (ownerAuthConfigured() && isOwner(request) &&
                    typeof parsed.client_name === "string" && parsed.client_name.trim() === parsed.client_name &&
                    parsed.client_name.length > 0 && parsed.client_name.length <= 120 &&
                    typeof parsed.destination_name === "string" && parsed.destination_name.trim() === parsed.destination_name &&
                    parsed.destination_name.length > 0 && parsed.destination_name.length <= 160) {
                  clientName = parsed.client_name;
                  destinationName = parsed.destination_name;
                }
              }
              if (process.env.JOBSIFT_OPERATOR_SHEET_UPDATE_ENABLED === "true" &&
                  process.env.JOBSIFT_NEON_TRANSFER_GUARD === "true" && ownerAuthConfigured() && isOwner(request) &&
                  profile.sheet_status === "ready" && typeof parsed.binding_sha256 === "string" &&
                  /^[0-9a-f]{64}$/.test(parsed.binding_sha256)) sheetBinding = parsed.binding_sha256;
            }
          } catch {
            sheetUrl = null;
            sheetBinding = null;
          }
        }
      }
      const managedLabelsVerified = !profile.private_labels || Boolean(clientName && destinationName);
      return { safeProfile, clientName, destinationName, sheetUrl, sheetBinding, pendingItems, managedLabelsVerified };
    });
    const managedLabelsUnavailable = decodedProfiles.some(profile => !profile.managedLabelsVerified);
    const targetIdentityCount = pinnedTarget ? decodedProfiles.filter(({ safeProfile }) =>
      safeProfile.profile_id === pinnedTarget.receipt.profile.profile_id).length : 0;
    const matchingProfiles = pinnedTarget ? decodedProfiles.filter(({ safeProfile, clientName, destinationName, sheetUrl, managedLabelsVerified }) =>
      safeProfile.operator_managed && safeProfile.private_labels && managedLabelsVerified &&
      safeProfile.profile_id === pinnedTarget.receipt.profile.profile_id &&
      clientName === pinnedTarget.receipt.profile.client_name &&
      destinationName === pinnedTarget.receipt.profile.destination_name &&
      sheetUrl === pinnedTarget.expectedSheetUrl) : [];
    const superseded = pinnedTarget && operatorSnapshot.complete && !operatorSnapshot.truncated && !managedLabelsUnavailable &&
      operatorSnapshot.observed_at && Date.parse(operatorSnapshot.observed_at) > Date.parse(pinnedTarget.confirmedRunUpdatedAt) &&
      targetIdentityCount === 1 && matchingProfiles.length === 1;
    const target = pinnedTarget && !superseded ? pinnedTarget.receipt : null;
    // An invalid or unreadable configured pin is uncertainty, not permission
    // to use an older catalogue. Only an absent pin preserves normal behavior.
    const targetHeld = targetConfigured && !superseded;
    const profilesWithCapabilities = decodedProfiles.map(({ safeProfile, clientName, destinationName, sheetUrl,
      sheetBinding, pendingItems, managedLabelsVerified }) => ({
      ...safeProfile,
      client_name: clientName,
      destination_name: destinationName,
      ...(sheetBinding && managedLabelsVerified && !targetHeld ? { sheet_binding_sha256: sheetBinding } : {}),
      pending_items: pendingItems,
      pending_items_truncated: pendingItems.length > 0 && safeProfile.pending_items_truncated,
      control_capability: safeProfile.operator_managed && managedLabelsVerified && !targetHeld
        ? issueOperatorCapability(operatorCapabilityKey(), safeProfile.profile_id) : null,
      sheet_handle: safeProfile.operator_managed && managedLabelsVerified && sheetUrl && !targetHeld
        ? issueSheetHandle(token, safeProfile.profile_id, sheetUrl) : null,
    }));
    return NextResponse.json(
      {
        data: {
          control_ready: !targetHeld,
          source_runtime: sourceRuntime,
          inventory,
          delivery,
          ...(target ? { targeted_paused_registration: target } : {}),
          operator_snapshot: {
            ...operatorSnapshot,
            complete: operatorSnapshot.complete && !managedLabelsUnavailable && !targetHeld,
            state_error: operatorSnapshot.state_error ?? (target
              ? "One paused registration is confirmed. Full client state is not verified; controls stay locked."
              : targetHeld
                ? "Targeted registration evidence is unavailable. Controls stay locked."
              : managedLabelsUnavailable
                ? "Registered client details could not be verified privately. Controls stay locked."
                : null),
            profiles: profilesWithCapabilities,
          },
        },
      },
      { headers: { "Cache-Control": "no-store" } },
    );
  } catch {
    return NextResponse.json(
      {
        error: {
          code: "CONTROL_STATUS_UNAVAILABLE",
          message: "Could not load JobSift workflow status.",
        },
      },
      { status: 503, headers: { "Cache-Control": "no-store" } },
    );
  }
}
