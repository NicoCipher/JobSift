import { randomUUID } from "node:crypto";
import { isOwner, ownerApiGuard, validOwnerLoginOrigin } from "../../../../lib/owner-auth";
import { NextRequest, NextResponse } from "next/server";
import { readSealedReview, validReviewKey } from "../../../../lib/review-transport";
import { validBatchId, validGenerationId } from "../../../../lib/control-validation";
import { deferredReviewEnabled, deferredReviewTicketProfile, issueDeferredReviewTicket } from "../../../../lib/deferred-review";
import { verifyOperatorCapability, operatorCapabilityKey } from "../../../../lib/operator-capability";
import { configuredOperatorProfilesRaw, isOperatorProfileAllowed } from "../../../../lib/operator-profiles";

export const dynamic = "force-dynamic";

const owner = "NicoCipher";
const repo = "JobSift";
const workflow = "client-review-batch.yml";
const reviewTitlePrefix = "Review client batch · ";

type GithubRun = {
  id: number;
  status: string;
  conclusion: string | null;
  display_title?: string | null;
};

type ReviewItem = {
  ordinal: number;
  title: string;
  company: string;
  application_link: string | null;
  source: string;
  posted_at: string | null;
  age_hours: number | null;
  location: string | null;
  remote_status: string;
  decision: string;
  matched_reasons: string[];
  review_reasons: string[];
  evidence_verified: boolean;
  release_ready: boolean;
  warnings: string[];
};

type ReviewSnapshot = {
  observed_at: string;
  profile_id: string;
  operator_managed: boolean;
  batch_id: string;
  generation_id: string;
  batch_status: string;
  selected_count: number;
  requested_quota: number;
  freshness_limit_hours: number | null;
  safe_to_release: boolean;
  recovery_required: boolean;
  error: string | null;
  items: ReviewItem[];
};

function githubToken() {
  return process.env.JOBSIFT_GITHUB_TOKEN?.trim() ?? "";
}

function reviewKey() {
  return process.env.JOBSIFT_PROVISIONING_KEY?.trim() ?? "";
}

function noStore(data: unknown, status = 200) {
  return NextResponse.json(data, {
    status,
    headers: { "Cache-Control": "no-store" },
  });
}

function invalid(message: string) {
  return noStore({ error: { code: "VALIDATION_ERROR", message } }, 400);
}

function unavailable() {
  return noStore(
    {
      error: {
        code: "CONTROL_NOT_CONFIGURED",
        message: "Production review controls are not configured on this deployment.",
      },
    },
    503,
  );
}

function validControlRequestId(value: string) {
  return /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i.test(
    value,
  );
}

function cleanString(value: unknown, max = 500): string {
  return typeof value === "string" ? value.trim().slice(0, max) : "";
}

function stringArray(value: unknown, maxItems = 40): string[] {
  if (!Array.isArray(value)) return [];
  return value
    .filter((item): item is string => typeof item === "string")
    .slice(0, maxItems)
    .map((item) => item.trim().slice(0, 500))
    .filter(Boolean);
}

function sanitizeReview(raw: unknown): ReviewSnapshot | null {
  if (!raw || typeof raw !== "object") return null;
  const value = raw as Record<string, unknown>;
  const profileId = cleanString(value.profile_id, 64).toLowerCase();
  const batchId = cleanString(value.batch_id, 160);
  const generationId = cleanString(value.generation_id, 80);
  const operatorManaged = value.operator_managed === true;
  if (
    !/^[0-9a-f]{16}$/.test(profileId) ||
    !validBatchId(batchId) ||
    !validGenerationId(generationId) ||
    (!operatorManaged &&
      !isOperatorProfileAllowed(configuredOperatorProfilesRaw(), profileId))
  ) {
    return null;
  }

  const rawItems = Array.isArray(value.items) ? value.items.slice(0, 5000) : [];
  const items: ReviewItem[] = [];
  for (const rawItem of rawItems) {
    if (!rawItem || typeof rawItem !== "object") return null;
    const item = rawItem as Record<string, unknown>;
    const ordinal = Number(item.ordinal);
    if (!Number.isInteger(ordinal) || ordinal < 1) return null;
    const age =
      typeof item.age_hours === "number" && Number.isFinite(item.age_hours)
        ? item.age_hours
        : null;
    items.push({
      ordinal,
      title: cleanString(item.title, 300),
      company: cleanString(item.company, 300),
      application_link: cleanString(item.application_link, 2000) || null,
      source: cleanString(item.source, 120),
      posted_at: cleanString(item.posted_at, 80) || null,
      age_hours: age,
      location: cleanString(item.location, 300) || null,
      remote_status: cleanString(item.remote_status, 40) || "unknown",
      decision: cleanString(item.decision, 40),
      matched_reasons: stringArray(item.matched_reasons),
      review_reasons: stringArray(item.review_reasons),
      evidence_verified: item.evidence_verified === true,
      release_ready: item.release_ready === true,
      warnings: stringArray(item.warnings),
    });
  }

  const selectedCount = Number(value.selected_count);
  const requestedQuota = Number(value.requested_quota);
  if (
    !Number.isInteger(selectedCount) ||
    selectedCount < 0 ||
    !Number.isInteger(requestedQuota) ||
    requestedQuota < selectedCount ||
    selectedCount !== items.length
  ) {
    return null;
  }

  return {
    observed_at: cleanString(value.observed_at, 80),
    profile_id: profileId,
    operator_managed: operatorManaged,
    batch_id: batchId,
    generation_id: generationId,
    batch_status: cleanString(value.batch_status, 40),
    selected_count: selectedCount,
    requested_quota: requestedQuota,
    freshness_limit_hours:
      typeof value.freshness_limit_hours === "number"
        ? value.freshness_limit_hours
        : null,
    safe_to_release: value.safe_to_release === true,
    recovery_required: value.recovery_required === true,
    error: cleanString(value.error, 1000) || null,
    items,
  };
}

function sanitizeDeferred(raw: unknown, profile: string) {
  if (!raw || typeof raw !== "object") return null;
  const value = raw as Record<string, unknown>;
  if (value.schema_version !== "operator-deferred-review-v1" || value.profile_id !== profile ||
    !Array.isArray(value.items) || value.items.length > 40) return null;
  const now = Date.now();
  const items = [];
  for (const item of value.items) {
    const applicationLink = cleanString(item?.application_link, 220);
    const expires = Date.parse(cleanString(item?.expires_at, 40));
    const ashby = /^https:\/\/jobs\.ashbyhq\.com\/[A-Za-z0-9][A-Za-z0-9._-]{0,127}\/[a-f0-9-]{36}$/.test(applicationLink);
    const workable = /^https:\/\/apply\.workable\.com\/(?:flosum|methods|lawnstarter|moneyfarm)\/j\/[A-Z0-9]{8,24}$/.test(applicationLink);
    const gem = applicationLink === item?.application_link && /^https:\/\/jobs\.gem\.com\/[A-Za-z0-9][A-Za-z0-9_-]{0,127}\/[A-Za-z0-9_-]{1,200}$/.test(applicationLink);
    const pinpoint = applicationLink === item?.application_link && /^https:\/\/[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.pinpointhq\.com\/en\/postings\/[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$/.test(applicationLink);
    const teamtailor = applicationLink === item?.application_link && /^https:\/\/[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.teamtailor\.com\/jobs\/[1-9][0-9]{0,19}-[a-z0-9]+(?:-[a-z0-9]+)*$/.test(applicationLink);
    const breezy = applicationLink === item?.application_link && /^https:\/\/[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.breezy\.hr\/p\/[a-f0-9]{10,32}(?:-[a-z0-9][a-z0-9-]{0,159})?$/.test(applicationLink);
    const personio = applicationLink === item?.application_link && /^https:\/\/[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.jobs\.personio\.(?:de|com)\/job\/[1-9][0-9]{0,19}(?:\?language=(?:en|de))?$/.test(applicationLink);
    if ((!ashby && !workable && !gem && !pinpoint && !teamtailor && !breezy && !personio) || !Number.isFinite(expires)) return null;
    if (expires > now) items.push({
      title: cleanString(item?.title, 160), company: cleanString(item?.company, 160),
      application_link: applicationLink, expires_at: new Date(expires).toISOString(),
    });
  }
  return { profile_id: profile, items };
}

async function github(path: string, init?: RequestInit) {
  const token = githubToken();
  if (!token) throw new Error("CONTROL_NOT_CONFIGURED");
  return fetch(`https://api.github.com/repos/${owner}/${repo}${path}`, {
    ...init,
    headers: {
      Accept: "application/vnd.github+json",
      Authorization: `Bearer ${token}`,
      "X-GitHub-Api-Version": "2022-11-28",
      "User-Agent": "JobSift-operator-review",
      ...(init?.headers ?? {}),
    },
    cache: "no-store",
    signal: AbortSignal.timeout(10000),
  });
}

export async function POST(request: NextRequest) {
  const ownerDenied = ownerApiGuard(request);
  if (ownerDenied) return ownerDenied;
  if (process.env.JOBSIFT_CANONICAL_PROFILE_DISPLAY_PIN?.trim()) {
    return NextResponse.json({ error: { code: "CONTROL_ADMISSION_HELD",
      message: "Read-only canonical client display is active. Live controls stay locked." } },
      { status: 503, headers: { "Cache-Control": "no-store" } });
  }
  const denyOrigin = () => noStore(
    { error: { code: "FORBIDDEN", message: "Cross-origin review requests are not allowed." } },
    403,
  );
  if (!validOwnerLoginOrigin(request)) return denyOrigin();
  const configured = githubToken() && validReviewKey(reviewKey());
  if (!configured) return unavailable();
  if (!request.headers.get("content-type")?.startsWith("application/json")) {
    return invalid("Expected a JSON review request.");
  }

  let body: Record<string, unknown>;
  try {
    const value = await request.json();
    if (!value || typeof value !== "object" || Array.isArray(value)) {
      return invalid("Invalid JSON review request.");
    }
    body = value as Record<string, unknown>;
  } catch {
    return invalid("Invalid JSON review request.");
  }

  const kind = body.evidence_kind ?? "batch";
  if (kind !== "batch" && kind !== "deferred") return invalid("Unknown Review evidence kind.");
  if (kind === "deferred" && (!deferredReviewEnabled() || !isOwner(request))) return unavailable();

  const profileId = cleanString(body.profile_id, 64).toLowerCase();
  const batchId = cleanString(body.batch_id, 160);
  const profileCapability = cleanString(body.profile_capability, 240);
  if (!/^[0-9a-f]{16}$/.test(profileId)) {
    return invalid("A valid delivery profile is required.");
  }
  if (
    !isOperatorProfileAllowed(configuredOperatorProfilesRaw(), profileId) &&
    !verifyOperatorCapability(operatorCapabilityKey(), profileId, profileCapability)
  ) {
    return noStore(
      { error: { code: "FORBIDDEN", message: "This client is not in the operator catalogue." } },
      403,
    );
  }
  if (kind === "deferred" ? Boolean(batchId) : !validBatchId(batchId)) {
    return invalid(kind === "deferred" ? "Deferred evidence cannot reference a batch." : "A valid prepared review batch is required.");
  }

  const controlRequestId = randomUUID();
  const response = await github(`/actions/workflows/${workflow}/dispatches`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      ref: "main",
      inputs: {
        profile_id: profileId,
        ...(kind === "deferred" ? { evidence_kind: kind } : { batch_id: batchId }),
        control_request_id: controlRequestId,
      },
    }),
  });
  if (response.status !== 204) {
    return noStore(
      {
        error: {
          code: "REVIEW_DISPATCH_FAILED",
          message: "JobSift could not start the authoritative review read.",
        },
      },
      502,
    );
  }
  return noStore(
    { data: { state: "queued", control_request_id: controlRequestId,
      ...(kind === "deferred" ? { deferred_ticket: issueDeferredReviewTicket(reviewKey(), controlRequestId, profileId) } : {}),
    } },
    202,
  );
}

export async function GET(request: NextRequest) {
  const ownerDenied = ownerApiGuard(request);
  if (ownerDenied) return ownerDenied;
  if (process.env.JOBSIFT_CANONICAL_PROFILE_DISPLAY_PIN?.trim()) {
    return NextResponse.json({ error: { code: "CONTROL_ADMISSION_HELD",
      message: "Read-only canonical client display is active. Live controls stay locked." } },
      { status: 503, headers: { "Cache-Control": "no-store" } });
  }
  if (!githubToken() || !validReviewKey(reviewKey())) return unavailable();
  const controlRequestId =
    request.nextUrl.searchParams.get("control_request_id")?.trim().toLowerCase() ?? "";
  if (!validControlRequestId(controlRequestId)) {
    return invalid("A valid review request ID is required.");
  }

  const kind = request.nextUrl.searchParams.get("evidence_kind") ?? "batch";
  if (kind !== "batch" && kind !== "deferred") return invalid("Unknown Review evidence kind.");
  let deferredProfile = null;
  if (kind === "deferred") {
    if (!deferredReviewEnabled() || !isOwner(request)) return unavailable();
    deferredProfile = deferredReviewTicketProfile(
      reviewKey(), controlRequestId, request.headers.get("x-jobsift-deferred-ticket") ?? "",
    );
    if (!deferredProfile) return noStore({ error: { code: "FORBIDDEN", message: "This Review read is not authorized." } }, 403);
  }

  try {
    const runsResponse = await github(
      `/actions/workflows/${workflow}/runs?branch=main&event=workflow_dispatch&per_page=100`,
    );
    if (!runsResponse.ok) throw new Error("runs");
    const runsBody = (await runsResponse.json()) as { workflow_runs?: GithubRun[] };
    const title = reviewTitlePrefix + controlRequestId;
    const run = (runsBody.workflow_runs ?? []).find(
      (item) => item.display_title === title,
    );
    if (!run) return noStore({ data: { state: "queued" } });
    if (run.status !== "completed") {
      return noStore({ data: { state: run.status || "running" } });
    }
    if (run.conclusion !== "success") {
      return noStore({
        data: {
          state: "failed",
          message: kind === "deferred" ? "JobSift could not load unverified candidates. Refresh client state before retrying." : "JobSift could not verify this review batch. Refresh client state before retrying.",
        },
      });
    }

    const jobsResponse = await github(`/actions/runs/${run.id}/jobs?per_page=100`);
    if (!jobsResponse.ok) throw new Error("jobs");
    const jobsBody = (await jobsResponse.json()) as {
      jobs?: Array<{ id: number; name: string }>;
    };
    const reviewJob = (jobsBody.jobs ?? []).find((job) => job.name === "review");
    if (!reviewJob) throw new Error("review job");

    const logsResponse = await github(`/actions/jobs/${reviewJob.id}/logs`);
    if (!logsResponse.ok) throw new Error("logs");
    const evidence = await readSealedReview(logsResponse, controlRequestId, reviewKey(), kind);
    if (deferredProfile) {
      const deferred = sanitizeDeferred(evidence, deferredProfile);
      if (!deferred) throw new Error("invalid deferred evidence");
      return noStore({ data: { state: "ready", deferred } });
    }
    const review = sanitizeReview(evidence);
    if (!review) throw new Error("invalid review evidence");

    return noStore({ data: { state: "ready", review } });
  } catch {
    return noStore(
      {
        error: {
          code: "REVIEW_STATUS_FAILED",
          message: "JobSift could not read the authoritative review evidence.",
        },
      },
      502,
    );
  }
}
