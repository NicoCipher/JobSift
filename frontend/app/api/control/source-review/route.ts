import { NextRequest, NextResponse } from "next/server";
import { ownerApiGuard } from "../../../../lib/owner-auth";
import { validProvisioningKey } from "../../../../lib/provisioning-crypto";
import {
  mergeSourceReviewSnapshots,
  readSealedSourceReview,
  sanitizeDurableNeedsReviewResponse,
  type SourceReviewSnapshot,
} from "../../../../lib/source-review";

export const dynamic = "force-dynamic";

const REPO = "https://api.github.com/repos/NicoCipher/JobSift";
const WORKFLOW = "review-source-search.yml";
const MAX_LOG_BYTES = 2_000_000;

type GithubRun = {
  id?: unknown;
  head_branch?: unknown;
  event?: unknown;
  conclusion?: unknown;
  updated_at?: unknown;
};

type GithubJob = {
  id?: unknown;
  name?: unknown;
  conclusion?: unknown;
};

function respond(data: unknown, status = 200) {
  return NextResponse.json(data, {
    status,
    headers: { "Cache-Control": "no-store" },
  });
}

function parseStoreUrl(raw: string): URL | null {
  try {
    const parsed = new URL(raw);
    if (
      parsed.protocol !== "https:" ||
      !parsed.hostname ||
      parsed.username ||
      parsed.password ||
      parsed.hash
    ) {
      return null;
    }
    return parsed;
  } catch {
    return null;
  }
}

function boundedInt(raw: string | null, fallback: number, min: number, max: number): number {
  if (!raw || !/^\d+$/.test(raw)) return fallback;
  const parsed = Number.parseInt(raw, 10);
  if (!Number.isSafeInteger(parsed)) return fallback;
  return Math.min(max, Math.max(min, parsed));
}

async function boundedLog(response: Response): Promise<string> {
  if (!response.body) return "";
  const reader = response.body.getReader();
  const chunks: Uint8Array[] = [];
  let total = 0;
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      total += value.byteLength;
      if (total > MAX_LOG_BYTES) {
        await reader.cancel();
        throw new Error("Review log exceeded byte cap.");
      }
      chunks.push(value);
    }
  } finally {
    reader.releaseLock();
  }
  const merged = new Uint8Array(total);
  let offset = 0;
  for (const chunk of chunks) {
    merged.set(chunk, offset);
    offset += chunk.byteLength;
  }
  return new TextDecoder("utf-8", { fatal: true }).decode(merged);
}

export async function GET(request: NextRequest) {
  const denied = ownerApiGuard(request);
  if (denied) return denied;

  const now = Date.now();
  const includeExpired = request.nextUrl.searchParams.get("include_expired") !== "false";
  const limit = boundedInt(request.nextUrl.searchParams.get("limit"), 500, 1, 2000);
  const offset = boundedInt(request.nextUrl.searchParams.get("offset"), 0, 0, 100_000);

  const storeUrlRaw = process.env.JOBSIFT_NEEDS_REVIEW_STORE_URL?.trim() ?? "";
  const storeToken = process.env.JOBSIFT_NEEDS_REVIEW_STORE_TOKEN?.trim() ?? "";
  if (storeUrlRaw || storeToken) {
    const storeUrl = parseStoreUrl(storeUrlRaw);
    if (!storeUrl || !storeToken) {
      return respond(
        {
          error: {
            code: "SOURCE_REVIEW_NOT_CONFIGURED",
            message: "Saved review history is only partially configured on this deployment.",
          },
        },
        503,
      );
    }
    storeUrl.searchParams.set("include_expired", includeExpired ? "true" : "false");
    storeUrl.searchParams.set("limit", String(limit));
    storeUrl.searchParams.set("offset", String(offset));
    try {
      const response = await fetch(storeUrl, {
        cache: "no-store",
        signal: AbortSignal.timeout(10_000),
        headers: {
          Accept: "application/json",
          Authorization: `Bearer ${storeToken}`,
          "User-Agent": "JobSift-source-review",
        },
      });
      if (!response.ok) throw new Error("Saved review history unavailable.");
      const body = (await response.json()) as { data?: unknown };
      const payload = sanitizeDurableNeedsReviewResponse(body.data ?? body, now);
      return respond({ data: payload });
    } catch {
      return respond(
        {
          error: {
            code: "SOURCE_REVIEW_LOAD_FAILED",
            message: "Could not load saved review history. Try again.",
          },
        },
        502,
      );
    }
  }

  const token = process.env.JOBSIFT_GITHUB_TOKEN?.trim() ?? "";
  const provisioningKey = process.env.JOBSIFT_PROVISIONING_KEY?.trim() ?? "";
  if (!token || !validProvisioningKey(provisioningKey)) {
    return respond(
      {
        error: {
          code: "SOURCE_REVIEW_NOT_CONFIGURED",
          message: "Private review lead access is not configured on this deployment.",
        },
      },
      503,
    );
  }

  const signal = AbortSignal.timeout(10_000);
  const gh = (path: string) =>
    fetch(REPO + path, {
      cache: "no-store",
      signal,
      headers: {
        Accept: "application/vnd.github+json",
        Authorization: `Bearer ${token}`,
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "JobSift-source-review",
      },
    });

  try {
    const runsResponse = await gh(
      `/actions/workflows/${WORKFLOW}/runs?branch=main&event=workflow_dispatch&status=success&per_page=10`,
    );
    if (!runsResponse.ok) throw new Error("Review runs unavailable.");
    const runsBody = (await runsResponse.json()) as { workflow_runs?: GithubRun[] };
    if (!Array.isArray(runsBody.workflow_runs)) throw new Error("Review runs malformed.");

    const snapshots: SourceReviewSnapshot[] = [];
    for (const run of runsBody.workflow_runs) {
      const finished = typeof run.updated_at === "string" ? Date.parse(run.updated_at) : NaN;
      if (
        typeof run.id !== "number" ||
        !Number.isSafeInteger(run.id) ||
        run.id <= 0 ||
        run.head_branch !== "main" ||
        run.event !== "workflow_dispatch" ||
        run.conclusion !== "success" ||
        !Number.isFinite(finished)
      ) {
        continue;
      }
      const jobsResponse = await gh(`/actions/runs/${run.id}/jobs?filter=latest&per_page=10`);
      if (!jobsResponse.ok) throw new Error("Review job unavailable.");
      const jobsBody = (await jobsResponse.json()) as { jobs?: GithubJob[] };
      const job = (jobsBody.jobs ?? []).find(
        (entry) => entry.name === "review" && entry.conclusion === "success",
      );
      if (!job || typeof job.id !== "number" || !Number.isSafeInteger(job.id) || job.id <= 0) {
        continue;
      }
      const logResponse = await gh(`/actions/jobs/${job.id}/logs`);
      if (!logResponse.ok) throw new Error("Review log unavailable.");
      const snapshot = readSealedSourceReview(
        await boundedLog(logResponse),
        provisioningKey,
        now,
      );
      if (snapshot) snapshots.push(snapshot);
    }

    const merged = mergeSourceReviewSnapshots(snapshots, now);
    const filtered = includeExpired ? merged.items : merged.items.filter((item) => !item.expired);
    return respond({
      data: {
        ...merged,
        items: filtered.slice(offset, offset + limit),
      },
    });
  } catch {
    return respond(
      {
        error: {
          code: "SOURCE_REVIEW_LOAD_FAILED",
          message: "Could not load sealed review leads. Try again.",
        },
      },
      502,
    );
  }
}
