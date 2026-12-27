import { readCanonicalProfileDisplay } from "./canonical-profile-display";
import { bounded, downloadHost, ownerIdentity, repoIdentity } from "./targeted-paused-registration-server";

const REPO = "NicoCipher/JobSift";
const ROOT = "https://api.github.com/repos/" + REPO;
const BRANCH = "diagnostic/canonical-profile-once-dec27";
const WORKFLOW = ".github/workflows/client-delivery-control.yml";
type Obj = Record<string, unknown>;
type Pin = { runId: string; headSha: string; profileId: string; pinSha256: string;
  clientName: string; destinationName: string };
function object(value: unknown): Obj | null {
  return value && typeof value === "object" && !Array.isArray(value) ? value as Obj : null;
}
function pin(raw: string): Pin | null {
  try {
    if (!raw || Buffer.byteLength(raw, "utf8") > 8192) return null;
    const p = object(JSON.parse(raw));
    const keys = ["runId","headSha","profileId","pinSha256","clientName","destinationName"];
    if (!p || Object.keys(p).length !== keys.length || !keys.every(key => Object.hasOwn(p,key))) return null;
    const text = (value: unknown, max: number) =>
      typeof value === "string" && value.length > 0 && value.length <= max && value.trim() === value;
    if (!text(p.runId,16) || !/^[1-9][0-9]*$/.test(String(p.runId)) || !Number.isSafeInteger(Number(p.runId)) ||
      !text(p.headSha,40) || !/^[0-9a-f]{40}$/.test(String(p.headSha)) ||
      !text(p.profileId,16) || !/^[0-9a-f]{16}$/.test(String(p.profileId)) ||
      !text(p.pinSha256,64) || !/^[0-9a-f]{64}$/.test(String(p.pinSha256)) ||
      !text(p.clientName,120) || !text(p.destinationName,160)) return null;
    return p as unknown as Pin;
  } catch { return null; }
}

/** Server-only exact protected run read, no browser run/profile input. */
export async function readPinnedCanonicalProfile(input: {
  rawPin: string; githubToken: string; provisioningKey: string; fetcher: typeof fetch;
}) {
  const p = pin(input.rawPin);
  if (!p || !input.githubToken || !input.provisioningKey) return null;
  const headers = { Accept: "application/vnd.github+json", Authorization: "Bearer " + input.githubToken,
    "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "JobSift-operator-control" };
  const request = (url: string, redirect: RequestRedirect, authorized: boolean) => input.fetcher(url, {
    method: "GET", headers: authorized ? headers : { Accept: "text/plain" }, redirect,
    credentials: "omit", cache: "no-store", referrerPolicy: "no-referrer", signal: AbortSignal.timeout(10000),
  });
  const metadata = async (path: string) => object(JSON.parse(await bounded(
    await request(ROOT + path, "error", true), 256 * 1024)));
  try {
    const run = await metadata("/actions/runs/" + p.runId);
    if (!run || run.id !== Number(p.runId) || run.run_attempt !== 1 || run.head_sha !== p.headSha ||
      run.head_branch !== BRANCH || run.path !== WORKFLOW || run.event !== "workflow_dispatch" ||
      run.status !== "completed" || run.conclusion !== "success" ||
      !repoIdentity(run.repository) || !repoIdentity(run.head_repository) ||
      !ownerIdentity(run.actor) || !ownerIdentity(run.triggering_actor)) return null;
    const catalogue = await metadata("/actions/runs/" + p.runId + "/attempts/1/jobs?per_page=100");
    if (!catalogue || catalogue.total_count !== 3 || !Array.isArray(catalogue.jobs) || catalogue.jobs.length !== 3) return null;
    const jobs = catalogue.jobs.map(object);
    if (jobs.some(job => !job || !Number.isSafeInteger(job.id) || Number(job.id) <= 0 ||
      job.run_id !== Number(p.runId) || job.run_attempt !== 1 || job.head_sha !== p.headSha ||
      job.status !== "completed") || new Set(jobs.map(job => job?.id)).size !== 3) return null;
    const active = jobs.filter(job => job?.name === "canonical-display-once" && job.conclusion === "success");
    if (active.length !== 1 ||
      jobs.filter(job => job?.name === "control" && job.conclusion === "skipped").length !== 1 ||
      jobs.filter(job => job?.name === "canonical-display-held" && job.conclusion === "skipped").length !== 1) return null;
    const job = active[0]!;
    const steps = Array.isArray(job.steps) ? job.steps.map(object).filter(step => step?.name === "Read one canonical profile") : [];
    if (steps.length !== 1 || steps[0]?.status !== "completed" || steps[0]?.conclusion !== "success") return null;
    let response = await request(ROOT + "/actions/jobs/" + String(job.id) + "/logs", "manual", true);
    if (response.status === 302) {
      const location = response.headers.get("location");
      await response.body?.cancel();
      if (!location) return null;
      const url = new URL(location);
      if (!downloadHost(url)) return null;
      response = await request(url.href, "error", false);
    }
    return readCanonicalProfileDisplay(await bounded(response, 1024 * 1024), input.provisioningKey, p,
      { id: p.runId, headSha: p.headSha, attempt: 1, workflow: WORKFLOW, event: "workflow_dispatch",
        conclusion: "success", headBranch: BRANCH, repositoryId: "1356268330", actorId: "155632225" });
  } catch { return null; }
}
