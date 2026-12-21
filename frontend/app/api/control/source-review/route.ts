import { NextRequest, NextResponse } from "next/server";
import { ownerApiGuard } from "../../../../lib/owner-auth";
import { validProvisioningKey } from "../../../../lib/provisioning-crypto";
import {
  mergeSourceReviewSnapshots,
  readSealedSourceReview,
  REVIEW_WINDOW_MS,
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

    const now = Date.now();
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
      if (finished < now - REVIEW_WINDOW_MS) continue;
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

    return respond({ data: mergeSourceReviewSnapshots(snapshots, now) });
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
