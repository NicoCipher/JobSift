type Row = Record<string, unknown>;
const row = (value: unknown): Row =>
  typeof value === "object" && value !== null && !Array.isArray(value) ? value as Row : {};
const rows = (value: unknown): Row[] => Array.isArray(value) ? value.map(row) : [];
const label = (value: unknown): string | null =>
  typeof value === "string" && value.trim() ? value.trim().slice(0, 120) : null;
const count = (value: unknown): number | null =>
  typeof value === "number" && Number.isSafeInteger(value) && value >= 0 ? value : null;
const date = (value: unknown): string | null =>
  typeof value === "string" && Number.isFinite(Date.parse(value)) ? value : null;

export type OwnerRunStage = { label: string; state: string; explanation: string };

function stage(name: string, item: Row | undefined, explanation: string): OwnerRunStage {
  const value = item ?? {};
  const allowed = ["success", "failure", "cancelled", "skipped", "timed_out", "action_required"];
  const current = ["queued", "waiting", "pending", "in_progress"];
  const conclusion = label(value.conclusion);
  const status = label(value.status);
  return { label: name, state: conclusion && allowed.includes(conclusion) ? conclusion
    : status && current.includes(status) ? status : "unverified", explanation };
}

export function ownerRunStages(jobsPayload: unknown): OwnerRunStage[] {
  const payload = row(jobsPayload);
  const jobs = rows(payload.jobs);
  const pick = (name: string) => jobs.find(job=>job.name === name);
  const persist = pick("persist-and-deliver");
  const steps = rows(persist?.steps);
  const step = (name: string) => steps.find(entry=>entry.name === name);
  const collectors = jobs.filter(job=>typeof job.name==="string"&&/^collect(?: |$)/.test(job.name));
  const completeCoverage = count(payload.total_count) === jobs.length;
  const failedCollector = collectors.find(job=>["failure","timed_out","cancelled"].includes(String(job.conclusion)));
  const activeCollector = collectors.find(job=>["in_progress","queued","waiting","pending"].includes(String(job.status)));
  const allComplete = completeCoverage && collectors.length > 0 && collectors.every(job=>job.conclusion==="success");
  const collection = failedCollector ?? activeCollector ?? (allComplete ? { conclusion:"success"} : undefined);
  return [
    stage("Plan the run",pick("plan"),"Choose which employer boards are due."),
    stage("Check employer boards",collection,"Find postings. This step does not confirm which links qualify."),
    stage("Save inventory",step("Persist shared inventory"),"Save what was collected. A completed step can still leave the inventory partial."),
    stage("Connect to Sheets",step("Configure Google credentials"),"Get permission to write to the registered destination."),
    stage("Run delivery checks",step("Deliver to active client profiles"),"Apply profile rules and check whether delivery can go ahead."),
  ];
}

export function ownerOverview(payload: unknown, aliases: readonly {profile_id:string;client_name:string;destination_name:string}[] = []) {
  const data = row(row(payload).data);
  const snapshot = row(data.operator_snapshot);
  const clients = rows(snapshot.profiles).slice(0, 100).map((profile,i)=>{
    const alias = aliases.find(entry=>entry.profile_id===profile.profile_id);
    return {
      name: label(profile.client_name) ?? label(alias?.client_name) ?? `Client ${i+1}`,
      destination: label(profile.destination_name) ?? label(alias?.destination_name) ?? "Registered Sheet",
      status: ["active","paused"].includes(String(profile.profile_status)) ? String(profile.profile_status) : null,
      sheetReady: profile.sheet_status === "ready" ? true : null,
      delivered: count(profile.delivered_today),
      dailyLimit: count(profile.daily_quota),
      recoveryRequired: profile.recovery_required === true,
    };
  });
  const inventory = row(data.inventory);
  const picked = rows(inventory.runs)[0];
  const id = count(picked?.id);
  const number = count(picked?.run_number);
  const latestRun = picked && id && number ? {
    id, number, observedAt: date(picked.updated_at),
    origin: picked.event === "schedule" ? "Scheduled" : picked.event === "workflow_dispatch" ? "Manual" : "Other",
    state: stage("Run", picked, "").state,
    url: `https://github.com/NicoCipher/JobSift/actions/runs/${id}`,
  } : null;
  return {
    observedAt: date(snapshot.observed_at),
    complete: snapshot.complete === true && snapshot.truncated === false && rows(snapshot.profiles).length <= 100,
    clients, latestRun,
  };
}
