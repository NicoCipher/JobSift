import { NextRequest, NextResponse } from "next/server";
import { ownerApiGuard } from "@/lib/owner-auth";
import { readTeamtailorReview, REVIEW_WINDOW_MS } from "@/lib/teamtailor-review";

export const dynamic = "force-dynamic";

const REPO = "https://api.github.com/repos/NicoCipher/JobSift";
const MAX_LOG = 64 * 1024;

function response(data: unknown, status = 200) {
  return NextResponse.json(data, { status, headers: { "Cache-Control": "private, no-store" } });
}

async function boundedLog(reply: Response) {
  const reader = reply.body?.getReader();
  if (!reader) throw new Error("Review evidence unavailable");
  let size = 0;
  let log = "";
  const decoder = new TextDecoder();
  try {
    for (;;) {
      const next = await reader.read();
      if (next.done) return log + decoder.decode();
      size += next.value.byteLength;
      if (size > MAX_LOG) throw new Error("Review evidence exceeds its limit");
      log += decoder.decode(next.value, { stream: true });
    }
  } finally {
    await reader.cancel().catch(() => {});
  }
}

export async function GET(request: NextRequest) {
  const denied = ownerApiGuard(request);
  if (denied) return denied;
  const token = process.env.JOBSIFT_GITHUB_TOKEN?.trim();
  if (!token) return response({ error: "Teamtailor review is not configured here." }, 503);
  const signal = AbortSignal.timeout(8000);
  const get = (path: string) => fetch(REPO + path, {
    cache: "no-store", signal,
    headers: { Accept: "application/vnd.github+json", Authorization: `Bearer ${token}` },
  });
  try {
    const runs = await get("/actions/workflows/teamtailor-review-leads.yml/runs?branch=main&event=workflow_dispatch&status=success&per_page=1");
    if (!runs.ok) throw new Error("Review runs unavailable");
    const data = await runs.json();
    if (!Array.isArray(data.workflow_runs)) throw new Error("Review runs malformed");
    const run = data.workflow_runs[0];
    if (!run) return response({ items: [] });
    const now = Date.now();
    const finished = Date.parse(run.updated_at);
    if (!Number.isSafeInteger(run.id) || run.id <= 0 || run.head_branch !== "main" ||
        run.event !== "workflow_dispatch" || run.conclusion !== "success" || !Number.isFinite(finished)) {
      throw new Error("Untrusted review run");
    }
    if (finished < now - REVIEW_WINDOW_MS) return response({ items: [] });
    const jobs = await get(`/actions/runs/${run.id}/jobs?filter=latest&per_page=10`);
    if (!jobs.ok) throw new Error("Review job unavailable");
    const job = (await jobs.json()).jobs?.find((row: { name?: string; conclusion?: string }) =>
      row.name === "review" && row.conclusion === "success");
    if (!Number.isSafeInteger(job?.id) || job.id <= 0) throw new Error("Invalid review job");
    const log = await get(`/actions/jobs/${job.id}/logs`);
    if (!log.ok) throw new Error("Review evidence unavailable");
    return response({ items: readTeamtailorReview(await boundedLog(log), now) });
  } catch {
    return response({ error: "Could not load Teamtailor leads. Try again." }, 502);
  }
}
