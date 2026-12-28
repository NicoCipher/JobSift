import { ownerWorkflowDefinitions, knownWorkflowDefinitionState, type WorkflowDefinitionStatus } from "./workflow-definition-status";
import { bounded } from "./targeted-paused-registration-server";

const repo = "NicoCipher/JobSift";

export async function readOwnerWorkflowDefinitions(token: string, fetcher: typeof fetch = fetch): Promise<WorkflowDefinitionStatus[]> {
  // Only exact fixed paths, bounded response, no redirects and no raw provider payloads.
  return Promise.all(ownerWorkflowDefinitions.map(async (workflow): Promise<WorkflowDefinitionStatus> => {
    const unknown: WorkflowDefinitionStatus = { key: workflow.key, state: "unknown", observed_at: null };
    if (!token.trim()) return unknown;
    try {
      const response = await fetcher(`https://api.github.com/repos/${repo}/actions/workflows/${workflow.file}`, {
        cache: "no-store", redirect: "error", signal: AbortSignal.timeout(5000),
        headers: { Accept: "application/vnd.github+json", Authorization: `Bearer ${token}`, "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "JobSift-owner-workflow-config" },
      });
      const raw: unknown = JSON.parse(await bounded(response, 16 * 1024));
      if (!raw || typeof raw !== "object" || Array.isArray(raw)) return unknown;
      const record = raw as Record<string, unknown>;
      if (!Number.isSafeInteger(record.id) || Number(record.id) <= 0 || record.path !== `.github/workflows/${workflow.file}` || !knownWorkflowDefinitionState(record.state)) return unknown;
      return { key: workflow.key, state: record.state, observed_at: new Date().toISOString() };
    } catch { return unknown; }
  }));
}
