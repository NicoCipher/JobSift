"use client";
import { useEffect, useState } from "react";
import { ownerWorkflowDefinitions, knownWorkflowDefinitionState, readBackupConnectionState, type BackupConnectionState, type WorkflowDefinitionStatus } from "@/lib/workflow-definition-status";

const backupLabels: Record<BackupConnectionState,string> = {
  verification_only: "Verification only. Dedicated GitHub App connection missing; backup cannot start a run.",
  missing: "Dedicated GitHub App connection missing; backup cannot start a run.",
  configured: "Connection setting present. Backup dispatch is not verified.",
  not_production: "Backup dispatch is not available in this environment.",
  unknown: "Configuration unknown.",
};

export function WorkflowDefinitionPanel() {
  const [rows, setRows] = useState<WorkflowDefinitionStatus[]>([]);
  const [backup, setBackup] = useState<BackupConnectionState>("unknown");
  const [loading, setLoading] = useState(true);
  const [refresh, setRefresh] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    void fetch("/api/control/workflows", { cache: "no-store", signal: controller.signal }).then(async response => {
      if (!response.ok) throw new Error("unavailable");
      const body = await response.json() as { data?: WorkflowDefinitionStatus[]; backup?: unknown };
      if (!Array.isArray(body.data)) throw new Error("unavailable");
      if (!controller.signal.aborted) { setRows(body.data); setBackup(readBackupConnectionState(body.backup)); }
    }).catch(() => { if (!controller.signal.aborted) { setRows([]); setBackup("unknown"); } }).finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [refresh]);
  return <div className="section-block"><h2>Workflow status</h2><p>GitHub workflow and backup connection configuration only. An enabled workflow may still be held by resource protection; these are not execution or delivery controls.</p><button type="button" disabled={loading} onClick={() => { setLoading(true); setRefresh(value => value+1); }}>{loading ? "Checking workflows…" : "Refresh workflow status"}</button><dl className="js-workflow-definitions">{ownerWorkflowDefinitions.map(workflow => {
    const status = rows.find(row => row.key === workflow.key);
    const known = status && knownWorkflowDefinitionState(status.state) && status.observed_at && Number.isFinite(Date.parse(status.observed_at));
    return <div key={workflow.key}><dt>{workflow.label}</dt><dd>{!known ? "Unknown" : status.state === "active" ? "Workflow enabled" : "Workflow disabled"}{known && <small> · Checked {new Date(status.observed_at!).toLocaleString()}</small>}</dd></div>;
  })}<div><dt>Backup timer connection</dt><dd>{loading ? "Checking…" : backupLabels[backup]}</dd></div></dl></div>;
}
