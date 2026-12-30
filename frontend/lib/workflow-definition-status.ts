// Definition metadata is separate from runtime/admission evidence.
export const ownerWorkflowDefinitions = [
  { key: "inventory", label: "Inventory refresh", file: "refresh-live-inventory.yml" },
  { key: "discovery", label: "Source discovery", file: "live-source-discovery.yml" },
  { key: "maintenance", label: "Database maintenance", file: "database-maintenance.yml" },
] as const;
export type OwnerWorkflowKey = typeof ownerWorkflowDefinitions[number]["key"];
export type WorkflowDefinitionState = "active" | "disabled_manually" | "disabled_inactivity" | "disabled_fork" | "unknown";
export type WorkflowDefinitionStatus = { key: OwnerWorkflowKey; state: WorkflowDefinitionState; observed_at: string | null };
export function knownWorkflowDefinitionState(value: unknown): value is Exclude<WorkflowDefinitionState,"unknown"> {
  return value === "active" || value === "disabled_manually" || value === "disabled_inactivity" || value === "disabled_fork";
}
