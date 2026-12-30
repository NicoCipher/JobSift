import { handleSchedule } from "@vercel/schedules";
import { start } from "workflow/api";
import { HookConflictError } from "workflow/errors";
import { backupVerificationToken, runInventoryBackup } from "../../../../lib/inventory-backup-timer";
import { reserveInventoryBackupSlot } from "../../../../workflows/inventory-backup";

export const runtime = "nodejs";
export const POST = handleSchedule(async (metadata) => {
  if (metadata.name !== "jobsift-inventory-backup" || metadata.source !== "static" || metadata.expression !== "55 * * * *") return;
  const claim = async (token: string) => {
    try {
      await start(reserveInventoryBackupSlot, [], { hook: { token, minRetention: "7 days" } });
      return true;
    } catch (error) {
      if (HookConflictError.is(error)) return false;
      // Unknown admission means no external dispatch; never try again blindly.
      throw error;
    }
  };
  const proof = backupVerificationToken(process.env);
  if (proof) {
    // Never call GitHub or reserve an actual inventory slot in verification mode.
    const admitted = await claim(proof);
    console.log(`JobSift inventory backup verification: ${admitted ? "admitted" : "already-claimed"}`);
    return;
  }
  const result = await runInventoryBackup(metadata.scheduledAt, process.env, (slot) => claim(`jobsift-inventory-backup:${slot}`));
  console.log(`JobSift inventory backup: ${result}`);
});
