import { NextRequest, NextResponse } from "next/server";
import { isOwner, ownerAuthConfigured, ownerApiGuard } from "../../../../lib/owner-auth";
import { readOwnerWorkflowDefinitions } from "../../../../lib/workflow-definition-status-server";

export const dynamic = "force-dynamic";

export async function GET(request: NextRequest) {
  const denied = ownerApiGuard(request);
  if (denied) return denied;
  // No fixture/dev fallback for real GitHub metadata at this entry point.
  if (!ownerAuthConfigured() || !isOwner(request)) return NextResponse.json({ error: { code: "OWNER_AUTH_REQUIRED", message: "Owner sign-in required." } }, { status: 401, headers: { "Cache-Control": "no-store" } });
  const data = await readOwnerWorkflowDefinitions(process.env.JOBSIFT_GITHUB_TOKEN ?? "");
  return NextResponse.json({ data }, { headers: { "Cache-Control": "no-store" } });
}
