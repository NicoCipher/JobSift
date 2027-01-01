import { NextRequest, NextResponse } from "next/server";
import { isOwner, ownerApiGuard, ownerAuthConfigured } from "@/lib/owner-auth";
import { chooseRecentRun, projectActivity, scheduledRunInRecentHistory, type ActivityFeed, type ActivityLane } from "@/lib/workflow-activity";

export const dynamic = "force-dynamic";
const prefix = "https://api.github.com/repos/NicoCipher/JobSift/actions";
const files = { discovery: "live-source-discovery.yml", inventory: "refresh-live-inventory.yml" } as const;
const noStore = { "Cache-Control": "no-store" };
const ttl = 45_000;
let cached: { value: ActivityFeed; at: number } | null = null;
let pending: Promise<ActivityFeed> | null = null;

async function metadata(path: string, token: string): Promise<unknown> {
  // Fixed repository, workflow and attempt paths; never accept a URL from the client.
  const result = await fetch(`${prefix}${path}`, {
    headers: {
      Accept: "application/vnd.github+json",
      "X-GitHub-Api-Version": "2022-11-28",
      "User-Agent": "JobSift-owner-activity",
      Authorization: `Bearer ${token}`,
    },
    cache: "no-store",
    redirect: "error",
    signal: AbortSignal.timeout(8000),
  });
  if (!result.ok) throw new Error("Activity unavailable");
  return result.json();
}
async function lane(kind: keyof typeof files, token: string): Promise<ActivityLane> {
  try {
    const list = await metadata(`/workflows/${files[kind]}/runs?branch=main&per_page=5`, token);
    const run = chooseRecentRun(list);
    if (run === "none") return { state: "none" };
    if (!run) return { state: "unavailable" };
    let jobs: unknown = null;
    try { jobs = await metadata(`/runs/${run.id}/attempts/${run.attempt}/jobs?per_page=100`, token); } catch { /* Report the run, not unobserved phases. */ }
    return { state:"reported", run:projectActivity(kind, run, jobs), scheduledHistory: scheduledRunInRecentHistory(list) };
  } catch {
    return { state: "unavailable" };
  }
}
async function feed(token: string): Promise<ActivityFeed> {
  // Reuse the existing workflow-status credential for read-only public metadata.
  // Never probe upstream without a configured token, including offline browser tests.
  if (!token) return { checkedAt:new Date().toISOString(),discovery:{state:"unavailable"},inventory:{state:"unavailable"},refreshAfterSeconds:300 };
  if (cached && Date.now() - cached.at < ttl) return cached.value;
  if (pending) return pending;
  pending = (async () => {
    const [discovery, inventory] = await Promise.all([lane("discovery", token), lane("inventory", token)]);
    const checkedAt = new Date().toISOString();
    const current = { checkedAt, discovery, inventory, refreshAfterSeconds:60 };
    cached = { value: current, at: Date.now() };
    return current;
  })();
  try { return await pending; } finally { pending = null; }
}

export async function GET(request: NextRequest) {
  const denied = ownerApiGuard(request);
  if (denied) return denied;
  if (!ownerAuthConfigured() || !isOwner(request)) return NextResponse.json({error:{message:"Owner sign-in is required."}}, {status:401,headers:noStore});
  const data = await feed(process.env.JOBSIFT_GITHUB_TOKEN?.trim() ?? "");
  return NextResponse.json({data}, {headers:noStore});
}
