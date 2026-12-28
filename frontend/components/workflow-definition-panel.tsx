"use client";
import { useEffect, useState } from "react";
import { ownerWorkflowDefinitions, knownWorkflowDefinitionState, type WorkflowDefinitionStatus } from "@/lib/workflow-definition-status";

export function WorkflowDefinitionPanel() {
  const [rows, setRows] = useState<WorkflowDefinitionStatus[]>([]);
  const [loading, setLoading] = useState(true);
  const [refresh, setRefresh] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    void fetch("/api/control/workflows", { cache: "no-store", signal: controller.signal }).then(async response => {
      if (!response.ok) throw new Error("unavailable");
      const body = await response.json() as { data?: WorkflowDefinitionStatus[] };
      if (!Array.isArray(body.data)) throw new Error("unavailable");
      if (!controller.signal.aborted) setRows(body.data);
    }).catch(() => { if (!controller.signal.aborted) setRows([]); }).finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [refresh]);
  return <div className="section-block"><h2>Workflow status</h2><p>GitHub configuration only. An enabled workflow may still be held by resource protection; these are not execution or delivery controls.</p><button type="button" disabled={loading} onClick={() => { setLoading(true); setRefresh(value => value+1); }}>{loading ? "Checking workflows…" : "Refresh workflow status"}</button><dl className="js-workflow-definitions">{ownerWorkflowDefinitions.map(workflow => {
    const status = rows.find(row => row.key === workflow.key);
    const known = status && knownWorkflowDefinitionState(status.state) && status.observed_at && Number.isFinite(Date.parse(status.observed_at));
    return <div key={workflow.key}><dt>{workflow.label}</dt><dd>{!known ? "Unknown" : status.state === "active" ? "Workflow enabled" : "Workflow disabled"}{known && <small> · Checked {new Date(status.observed_at!).toLocaleString()}</small>}</dd></div>;
  })}</dl></div>;
}
