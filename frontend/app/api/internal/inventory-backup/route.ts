import { handleSchedule } from "@vercel/schedules";
import { start } from "workflow/api";
import { HookConflictError } from "workflow/errors";
import { runInventoryBackup } from "../../../../lib/inventory-backup-timer";
import { reserveInventoryBackupSlot } from "../../../../workflows/inventory-backup";

export const runtime = "nodejs";
export const POST = handleSchedule(async (metadata) => {
  if (metadata.name !== "jobsift-inventory-backup" || metadata.source !== "static" || metadata.expression !== "55 * * * *") return;
  const result = await runInventoryBackup(metadata.scheduledAt, process.env, async (slot) => {
    try {
      await start(reserveInventoryBackupSlot, [], { hook: { token: `jobsift-inventory-backup:${slot}`, minRetention: "7 days" } });
      return true;
    } catch (error) {
      if (HookConflictError.is(error)) return false;
      // Unknown admission means no external dispatch; never try again blindly.
      throw error;
    }
  });
  console.log(`JobSift inventory backup: ${result}`);
});
