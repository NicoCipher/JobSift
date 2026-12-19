import { NextRequest, NextResponse } from "next/server";
import { GET as readStatus } from "../../control/status/route";
import { isOwner, ownerAuthConfigured } from "@/lib/owner-auth";
import { ownerOverview, ownerRunStages } from "@/lib/owner-overview";
import { configuredOperatorProfilesRaw, parseOperatorProfiles } from "@/lib/operator-profiles";

export const dynamic = "force-dynamic";
const headers = { "Cache-Control": "private, no-store" };

export async function GET(request: NextRequest) {
  if (!ownerAuthConfigured() || !isOwner(request)) {
    return NextResponse.json({ error: "Owner sign-in is required." }, {
      status: ownerAuthConfigured() ? 401 : 503, headers,
    });
  }
  if (request.nextUrl.search) {
    return NextResponse.json({ error: "This overview does not accept query parameters." }, { status:400, headers });
  }
  const status = await readStatus(request);
  if (!status.ok) {
    return NextResponse.json({ error: "Private status is temporarily unavailable." }, { status:503, headers });
  }
  const overview = ownerOverview(await status.json(),parseOperatorProfiles(configuredOperatorProfilesRaw()));
  let stages = ownerRunStages(null);
  const token = process.env.JOBSIFT_GITHUB_TOKEN?.trim();
  if (overview.latestRun && token) {
    try {
      const response = await fetch(`https://api.github.com/repos/NicoCipher/JobSift/actions/runs/${overview.latestRun.id}/jobs?per_page=100`, {
        headers: { Authorization:`Bearer ${token}`, Accept:"application/vnd.github+json", "X-GitHub-Api-Version":"2022-11-28", "User-Agent":"JobSift-owner-overview" },
        cache:"no-store", signal:AbortSignal.timeout(6000), redirect:"error",
      });
      if (response.ok) stages = ownerRunStages(await response.json());
    } catch { /* Missing evidence remains explicitly unverified. */ }
  }
  return NextResponse.json({ data:{ ...overview, stages } }, { headers });
}
