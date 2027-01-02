"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { ExternalLink } from "@/components/external-link";
import { UiIcon } from "@/components/ui-icon";
import { providerNames, terminalRunAge, type ActivityFeed, type ActivityLane, type ActivityRun, type ActivityStage, type ActivityState, type ProviderBatchProgress } from "@/lib/workflow-activity";

const labels: Record<string, string> = {
  discover: "Find & check job boards", plan: "Choose boards to search", search: "Search employer boards",
  save: "Save inventory", deliver: "Verify & deliver to Sheets", "protected-search": "Search only (no Sheet delivery)",
  "registered-delivery": "Verify & deliver registered jobs", "prepared-delivery": "Process prepared deliveries",
};
const states: Record<ActivityState,string> = {
  queued:"Queued", running:"In progress", complete:"Finished", failed:"Failed", stopped:"Stopped",
  skipped:"Skipped", waiting:"Waiting", unknown:"Not reported",
};
const tone = (state: ActivityState) => state === "complete" ? "success" : state === "running" ? "info" : state === "failed" || state === "stopped" ? "error" : "neutral";
function dateLabel(value:string) {
  const time = new Date(value);
  return Number.isNaN(time.getTime()) ? "Time not reported" : new Intl.DateTimeFormat(undefined,{month:"short",day:"numeric",hour:"numeric",minute:"2-digit"}).format(time);
}
function summary(run: ActivityRun) {
  const current = run.stages.find(stage => stage.state === "running");
  const failed = run.stages.find(stage => stage.state === "failed" || stage.state === "stopped");
  if (run.state === "running") return current ? `${labels[current.key]} in progress` : "Run is active; waiting for the next stage";
  if (run.state === "queued") return "Waiting to start";
  if (run.state === "failed" || run.state === "stopped") return failed ? `Stopped at: ${labels[failed.key]}` : "Run stopped; check its details for the failed step";
  if (run.state === "complete") return "Run finished";
  return states[run.state] ?? "Status not reported";
}
function ProviderBreakdown({providers}:{providers:ProviderBatchProgress[]}) {
  return <div className="js-activity-provider-breakdown">
    <p className="metadata">{providers.length} ATS platform{providers.length === 1 ? "" : "s"} reported in this run · batches ended</p>
    <ul aria-label="Reported search batches by ATS">{providers.map(item=>{
      const issues = [item.failed ? `${item.failed} failed` : null,item.stopped ? `${item.stopped} stopped` : null,item.skipped ? `${item.skipped} skipped` : null,item.unknown ? `${item.unknown} unreported` : null].filter(Boolean).join(", ");
      return <li key={item.provider}><span>{providerNames[item.provider]}</span><strong>{item.ended}/{item.total}</strong>{issues ? <small>{issues}</small> : null}</li>;
    })}</ul>
    <p className="metadata">Batches are groups of board checks, not jobs found. Other ATS health is not established by this run.</p>
  </div>;
}
function Stage({stage}:{stage:ActivityStage}) {
  const counts = stage.reported;
  return <li className="js-activity-stage" data-tone={tone(stage.state)}>
    <span className="js-activity-dot" aria-hidden="true" />
    <div className="js-activity-stage-text"><strong>{labels[stage.key] ?? "Stage"}</strong>
      {counts && Number.isSafeInteger(counts.finished) && Number.isSafeInteger(counts.total) && counts.total > 0 && counts.finished <= counts.total ? <span>{counts.finished} of {counts.total} reported batches finished</span> : null}
    </div>
    <span className="js-activity-state">{states[stage.state] ?? "Not reported"}</span>
    {stage.providers?.length ? <ProviderBreakdown providers={stage.providers}/> : null}
  </li>;
}
const workflowHistory = {
  discovery: {href:"https://github.com/NicoCipher/JobSift/actions/workflows/live-source-discovery.yml",label:"Discovery history"},
  inventory: {href:"https://github.com/NicoCipher/JobSift/actions/workflows/refresh-live-inventory.yml",label:"Inventory history"},
} as const;

function Lane({title,kind,lane,checkedAt}:{title:string;kind:keyof typeof workflowHistory;lane:ActivityLane;checkedAt?:string}) {
  const history=workflowHistory[kind];
  const historyLink=<ExternalLink href={history.href} className="js-activity-link">{history.label}</ExternalLink>;
  if (lane.state !== "reported") return <div className="js-activity-lane"><h3>{title}</h3><p className="metadata">{lane.state === "none" ? "No recent runs reported." : "Activity is temporarily unavailable."}</p>{historyLink}</div>;
  const {run} = lane;
  const age = terminalRunAge(run,checkedAt);
  return <div className="js-activity-lane">
    <div className="js-activity-lane-head"><div><h3>{title}</h3><span className="metadata">Run #{run.number} · {dateLabel(run.updatedAt)}</span></div>
      <ExternalLink href={run.url} className="js-activity-link">Details</ExternalLink></div>
    <p className="js-activity-summary" data-tone={tone(run.state)}>{summary(run)}</p>
    {run.trigger === "schedule" ? <p className="metadata">Scheduled run</p> :
      run.trigger === "workflow_dispatch" ? <p className="metadata">Requested separately</p> : null}
    {run.trigger === "workflow_dispatch" && lane.scheduledHistory?.state === "reported" ?
      <p className="metadata">Latest scheduled run reported: #{lane.scheduledHistory.number} · {dateLabel(lane.scheduledHistory.createdAt)} · {states[lane.scheduledHistory.runState]}</p> :
      run.trigger === "workflow_dispatch" && lane.scheduledHistory?.state === "not_in_recent" ?
        <p className="metadata">No scheduled run in the {lane.scheduledHistory.checkedRuns} recent results.</p> : null}
    {age ? <p className="metadata">Run created {age} before last check. No active run reported then.</p> : null}
    {run.mode === "public-only" ? <p className="metadata">Public board search only; this run does not save boards to the database.</p> : null}
    {!run.metadataComplete ? <p className="metadata">The run is reported, but its stage details are unavailable.</p> : null}
    <ol className="js-activity-stages" aria-label={`${title} stages`}>{run.stages.map(stage=><Stage key={stage.key} stage={stage}/>)}</ol>
    {run.mode === "protected-search" ? <p className="metadata">This search does not write to Sheets.</p> : null}
    {historyLink}
  </div>;
}

export function WorkflowActivity() {
  const [activity,setActivity] = useState<ActivityFeed|null>(null);
  const [loading,setLoading] = useState(true);
  const [error,setError] = useState(false);
  const delay = useRef(120_000);
  const inFlight = useRef<AbortController|null>(null);
  const refresh = useCallback(async () => {
    if (inFlight.current) return;
    const controller = new AbortController();
    inFlight.current = controller;
    setLoading(true);
    try {
      const response = await fetch("/api/control/activity", {cache:"no-store",signal:controller.signal});
      if (!response.ok) throw new Error("Activity unavailable");
      const {data} = await response.json() as {data?:ActivityFeed};
      if (!data || typeof data.checkedAt !== "string" || !data.discovery || !data.inventory) throw new Error("Activity unavailable");
      setActivity(data);setError(false);
      const active = [data.discovery,data.inventory].some(l=>l.state === "reported" && (l.run.state === "running" || l.run.state === "queued"));
      delay.current = Math.max(data.refreshAfterSeconds === 300 ? 300_000 : 60_000, active ? 60_000 : 120_000);
    } catch {
      if (!controller.signal.aborted) {setError(true);delay.current=120_000;}
    } finally {
      if (inFlight.current === controller) inFlight.current = null;
      if (!controller.signal.aborted) setLoading(false);
    }
  },[]);
  useEffect(() => {
    let active = true;
    let timer:number|undefined;
    const clear = () => {if(timer!==undefined)window.clearTimeout(timer);timer=undefined;};
    const loop = async () => {
      clear();
      if (!active || document.hidden) return;
      await refresh();
      if(active && !document.hidden){clear();timer=window.setTimeout(loop,delay.current);}
    };
    const visibility = () => { if(document.hidden)clear();else void loop(); };
    void loop();document.addEventListener("visibilitychange",visibility);
    return () => {active=false;clear();document.removeEventListener("visibilitychange",visibility);const current=inFlight.current;inFlight.current=null;current?.abort();};
  },[refresh]);
  return <section className="section-block js-activity-panel" aria-labelledby="jobsift-activity-title">
    <div className="js-activity-header"><h2 id="jobsift-activity-title"><UiIcon name="activity" size={21}/> JobSift activity</h2>
      <button className="secondary-action js-activity-refresh" type="button" disabled={loading} onClick={()=>void refresh()} aria-label="Refresh activity"><UiIcon name="refresh" size={16}/><span>{loading ? "Checking…" : "Refresh"}</span></button></div>
    <p className="metadata js-activity-check" role="status" aria-live="polite">{error ? activity ? `Refresh failed. Showing the report checked ${dateLabel(activity.checkedAt)}.` : "Could not load activity. Try Refresh again." : activity ? `Checked ${dateLabel(activity.checkedAt)} · Auto-updates` : "Checking activity…"}</p>
    {activity ? <><Lane title="Board discovery" kind="discovery" lane={activity.discovery} checkedAt={!error&&!loading?activity.checkedAt:undefined}/><Lane title="Job search to delivery" kind="inventory" lane={activity.inventory} checkedAt={!error&&!loading?activity.checkedAt:undefined}/></> : null}
    <p className="metadata js-activity-note">Finished steps do not confirm new rows in your Sheet.</p>
  </section>;
}
