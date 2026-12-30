import { handleSchedule } from "@vercel/schedules";
import { runInventoryBackup } from "../../../../lib/inventory-backup-timer";

export const runtime = "nodejs";
export const POST = handleSchedule(async (metadata) => {
  if (metadata.name !== "jobsift-inventory-backup" || metadata.source !== "static" || metadata.expression !== "55 * * * *") return;
  const result = await runInventoryBackup(metadata.scheduledAt, process.env);
  console.log(`JobSift inventory backup: ${result}`);
});
