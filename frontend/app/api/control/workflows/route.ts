import { NextRequest, NextResponse } from "next/server";
import { isOwner, ownerAuthConfigured, ownerApiGuard } from "../../../../lib/owner-auth";
import { readOwnerWorkflowDefinitions } from "../../../../lib/workflow-definition-status-server";
import { backupVerificationToken } from "../../../../lib/inventory-backup-timer";
import type { BackupConnectionState } from "../../../../lib/workflow-definition-status";

export const dynamic = "force-dynamic";

export async function GET(request: NextRequest) {
  const denied = ownerApiGuard(request);
  if (denied) return denied;
  // No fixture/dev fallback for real GitHub metadata at this entry point.
  if (!ownerAuthConfigured() || !isOwner(request)) return NextResponse.json({ error: { code: "OWNER_AUTH_REQUIRED", message: "Owner sign-in required." } }, { status: 401, headers: { "Cache-Control": "no-store" } });
  const data = await readOwnerWorkflowDefinitions(process.env.JOBSIFT_GITHUB_TOKEN ?? "");
  // Report configuration presence only. Do not parse, copy, sign or expose
  // credential content or deployment identifiers, and never probe the timer.
  const backup: BackupConnectionState = process.env.VERCEL_ENV !== "production" ? "not_production"
    : process.env.JOBSIFT_BACKUP_TIMER_APP ? "configured"
    : backupVerificationToken(process.env) ? "verification_only" : "missing";
  return NextResponse.json({ data, backup }, { headers: { "Cache-Control": "no-store" } });
}
