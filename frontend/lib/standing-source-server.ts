import { createHash } from "node:crypto";
import { inflateRawSync } from "node:zlib";

const repository = "/repos/NicoCipher/JobSift";
const workflow = "refresh-live-inventory.yml";
const environment = "jobsift-standing-source-runtime";
const repoId = 1356268330;
const ownerId = 155632225;
const envId = 32448480455;
const hash = (value: unknown, size: number): value is string =>
  typeof value === "string" && new RegExp(`^[0-9a-f]{${size}}$`).test(value) && !/^0+$/.test(value);
type Row = Record<string, unknown>;
const object = (value: unknown): Row => value !== null && typeof value === "object" && !Array.isArray(value) ? value as Row : {};
const rows = (value: unknown): Row[] => Array.isArray(value) ? value.map(object) : [];
const sha = (bytes: Buffer) => createHash("sha256").update(bytes).digest("hex");
const held: SourceRuntimeStatus = { ready: false, request: null };
export type SourceRuntimeStatus = { ready: boolean; request: { request_id: string; state: "pending" | "held" | "settled" | "unknown"; run_id: number | null } | null };

async function get(path: string, token: string, fetcher: typeof fetch): Promise<Row> {
  const response = await fetcher(`https://api.github.com${path}`, { headers: {
    Accept: "application/vnd.github+json", Authorization: `Bearer ${token}`, "X-GitHub-Api-Version": "2022-11-28",
    "User-Agent": "JobSift-standing-source-control",
  }, cache: "no-store", signal: AbortSignal.timeout(10000) });
  if (!response.ok) throw new Error("Standing source metadata unavailable");
  return object(await response.json());
}

type Prepared = { ready: true; head: string; scope: string; workflowId: number };
async function readiness(token: string, fetcher: typeof fetch): Promise<Prepared | null> {
  try {
    if (!token) return null;
    const enabled = await get(`${repository}/actions/variables/JOBSIFT_RECURRING_INDEX_JOURNAL_ENABLED`, token, fetcher);
    if (enabled.name !== "JOBSIFT_RECURRING_INDEX_JOURNAL_ENABLED" || enabled.value !== "true") return null;
    const [actor, repo, guard, definition, ref, env, policies, vars, secrets] = await Promise.all([
      get("/user", token, fetcher), get(repository, token, fetcher),
      get(`${repository}/actions/variables/JOBSIFT_NEON_TRANSFER_GUARD`, token, fetcher),
      get(`${repository}/actions/workflows/${workflow}`, token, fetcher), get(`${repository}/git/ref/heads/main`, token, fetcher),
      get(`${repository}/environments/${environment}`, token, fetcher),
      get(`${repository}/environments/${environment}/deployment-branch-policies`, token, fetcher),
      get(`${repository}/environments/${environment}/variables?per_page=100`, token, fetcher),
      get(`${repository}/environments/${environment}/secrets?per_page=100`, token, fetcher),
    ]);
    if (actor.id !== ownerId || repo.id !== repoId || object(repo.owner).id !== ownerId || guard.value !== "true" ||
        definition.state !== "active" || !Number.isSafeInteger(definition.id) || definition.path !== `.github/workflows/${workflow}` ||
        env.id !== envId || env.name !== environment || env.can_admins_bypass === true ||
        !Array.isArray(env.protection_rules) || rows(env.protection_rules).some(rule => rule.type !== "branch_policy") ||
        object(env.deployment_branch_policy).protected_branches !== false || object(env.deployment_branch_policy).custom_branch_policies !== true ||
        policies.total_count !== 1 || rows(policies.branch_policies).length !== 1 ||
        rows(policies.branch_policies)[0].name !== "main" || (rows(policies.branch_policies)[0].type ?? "branch") !== "branch") return null;
    const variableRows=rows(vars.variables), secretRows=rows(secrets.secrets);
    if (vars.total_count !== variableRows.length || secrets.total_count !== secretRows.length) return null;
    const values = new Map(variableRows.map(v=>[v.name,v.value]));
    const names = new Set(secretRows.map(v=>v.name));
    const head=object(ref.object).sha, sourceScope=values.get("JOBSIFT_INDEX_HCL_RUNTIME_SOURCE_CONFIG_SHA");
    if (ref.ref !== "refs/heads/main" || !hash(head,40) || values.get("JOBSIFT_INDEX_HCL_RUNTIME_HEAD") !== head || !hash(sourceScope,64) ||
        !hash(values.get("JOBSIFT_INDEX_HCL_RUNTIME_BINDING_SHA"),64) || !hash(values.get("JOBSIFT_INDEX_HCL_RUNTIME_ORIGINAL_SETUP_SHA"),64) ||
        typeof values.get("JOBSIFT_INDEX_HCL_RUNTIME_RECIPIENT") !== "string" ||
        !["JOBSIFT_INDEX_HCL_RUNTIME_BINDING_RECEIPT","JOBSIFT_INDEX_HCL_RUNTIME_ORIGINAL_SETUP",
          "JOBSIFT_INDEX_HCL_CONTINUATION_MANAGED_BRIEF","JOBSIFT_INDEX_JOURNAL_AEAD_KEY","JOBSIFT_INDEX_WRITER_APP_PEM"].every(n=>names.has(n))) return null;
    return { ready:true, head, scope:sourceScope, workflowId:definition.id as number };
  } catch { return null; }
}

export async function standingSourceReady(token: string, fetcher: typeof fetch = fetch): Promise<boolean> {
  return (await readiness(token, fetcher)) !== null;
}

async function boundedArchive(id:number, token:string, expectedDigest:string, fetcher:typeof fetch):Promise<Buffer> {
  let response=await fetcher(`https://api.github.com${repository}/actions/artifacts/${id}/zip`,{headers:{
    Accept:"application/vnd.github+json",Authorization:`Bearer ${token}`,"X-GitHub-Api-Version":"2022-11-28",
    "User-Agent":"JobSift-standing-source-control"},redirect:"manual",cache:"no-store",signal:AbortSignal.timeout(10000)});
  // One GitHub-issued storage redirect, explicitly without GitHub credentials.
  if ([302,303,307].includes(response.status)) {
    const target=new URL(response.headers.get("location") ?? "");
    if(target.protocol!=="https:"||target.username||target.password||target.port||
       !(/^[a-z0-9-]+\.blob\.core\.windows\.net$/.test(target.hostname)||target.hostname.endsWith(".actions.githubusercontent.com")||target.hostname.endsWith(".githubusercontent.com")))
      throw new Error("Source receipt redirect held");
    response=await fetcher(target.toString(),{redirect:"error",cache:"no-store",signal:AbortSignal.timeout(10000)});
  }
  if (!response.ok || !response.body) throw new Error("Source receipt unavailable");
  const reader=response.body.getReader(), chunks:Buffer[]=[]; let size=0;
  try { for (;;) { const next=await reader.read(); if(next.done) break; size+=next.value.byteLength;
    if(size>16384) throw new Error("Source receipt too large"); chunks.push(Buffer.from(next.value)); } }
  finally { await reader.cancel(); }
  const zip=Buffer.concat(chunks);
  if (`sha256:${sha(zip)}`!==expectedDigest) throw new Error("Source receipt archive mismatch");
  return zip;
}

function exactReceiptFile(zip:Buffer):Buffer {
  const fail=()=>{throw new Error("Source receipt archive invalid");};
  if(zip.length<98 || zip.length>16384) return fail();
  const end=zip.length-22;
  if(zip.readUInt32LE(end)!==0x06054b50 || zip.readUInt16LE(end+4)!==0 || zip.readUInt16LE(end+6)!==0 ||
     zip.readUInt16LE(end+8)!==1 || zip.readUInt16LE(end+10)!==1 || zip.readUInt16LE(end+20)!==0) return fail();
  const central=zip.readUInt32LE(end+16), centralSize=zip.readUInt32LE(end+12);
  if(central<30 || central+centralSize!==end || centralSize<46 || zip.readUInt32LE(central)!==0x02014b50) return fail();
  const flags=zip.readUInt16LE(central+8), method=zip.readUInt16LE(central+10), compressed=zip.readUInt32LE(central+20), size=zip.readUInt32LE(central+24);
  const nameLen=zip.readUInt16LE(central+28), extraLen=zip.readUInt16LE(central+30), commentLen=zip.readUInt16LE(central+32);
  if(flags&1 || ![0,8].includes(method) || size<1 || size>2048 || compressed<1 || compressed>16384 ||
     central+46+nameLen+extraLen+commentLen!==end || zip.readUInt32LE(central+42)!==0 ||
     !zip.subarray(central+46,central+46+nameLen).equals(Buffer.from("jobsift-source-receipt.json")) ||
     zip.readUInt32LE(0)!==0x04034b50 || zip.readUInt16LE(6)!==flags || zip.readUInt16LE(8)!==method ||
     zip.readUInt16LE(26)!==nameLen || !zip.subarray(30,30+nameLen).equals(Buffer.from("jobsift-source-receipt.json"))) return fail();
  const start=30+nameLen+zip.readUInt16LE(28), finish=start+compressed;
  if(finish>central || ![0,12,16].includes(central-finish)) return fail();
  const body=method===0?zip.subarray(start,finish):inflateRawSync(zip.subarray(start,finish),{maxOutputLength:2048});
  if(body.length!==size) return fail();
  return body;
}

function parseReceipt(data:Buffer, run:Row, scope:string):"settled"|"held" {
  const raw=data.toString("utf8"), parsed=object(JSON.parse(raw));
  const canonical=JSON.stringify(Object.fromEntries(Object.entries(parsed).sort(([a],[b])=>a<b?-1:a>b?1:0)));
  const time=new Date(String(run.created_at));
  const hour=Number.isFinite(time.valueOf())?new Date(Math.floor(time.valueOf()/3600000)*3600000).toISOString().replace(".000Z","+00:00"):"";
  if(canonical!==raw || Object.keys(parsed).sort().join(",")!=="checkpoint_sha,original_hour,run_id,source_scope_sha256,state,terminal_evidence_sha256,version" ||
     parsed.version!=="jobsift-source-run-receipt-v1" || parsed.run_id!==run.id || parsed.source_scope_sha256!==scope ||
     parsed.original_hour!==hour || !hash(parsed.checkpoint_sha,40) ||
     (parsed.state==="settled"?!hash(parsed.terminal_evidence_sha256,64):parsed.state!=="held"||parsed.terminal_evidence_sha256!==null))
    throw new Error("Source receipt invalid");
  return parsed.state as "settled"|"held";
}

let readinessCache:{key:string;expires:number;value:Prepared|null}|null=null;
export async function standingSourceStatus(token:string, requestId:string|null, fetcher:typeof fetch=fetch):Promise<SourceRuntimeStatus> {
  const key=sha(Buffer.from(token));
  const cached=fetcher===fetch && readinessCache?.key===key && Date.now()<readinessCache.expires;
  const current=cached ? readinessCache!.value : await readiness(token,fetcher);
  if(fetcher===fetch && !cached) readinessCache={key,expires:Date.now()+30000,value:current};
  if(!current) return held;
  const base:SourceRuntimeStatus={ready:true,request:null};
  if(!requestId) return base;
  const unknown={request_id:requestId,state:"unknown" as const,run_id:null};
  try {
    const since=new Date(Date.now()-86400000).toISOString();
    const runs=await get(`${repository}/actions/workflows/${workflow}/runs?branch=main&event=workflow_dispatch&created=${encodeURIComponent(`>=${since}`)}&per_page=100`,token,fetcher);
    const allRuns=rows(runs.workflow_runs);
    if(runs.total_count!==allRuns.length || allRuns.length>100) return {...base,request:unknown};
    const matched=allRuns.filter(r=>r.display_title===`JobSift source control · ${requestId}`);
    if(matched.length!==1) return {...base,request:unknown};
    const run=matched[0];
    if(!Number.isSafeInteger(run.id)||run.run_attempt!==1||run.head_branch!=="main"||run.head_sha!==current.head||
       run.workflow_id!==current.workflowId||run.event!=="workflow_dispatch"||object(run.repository).id!==repoId||
       object(run.head_repository).id!==repoId||object(run.actor).id!==ownerId||object(run.triggering_actor).id!==ownerId) return {...base,request:unknown};
    const status={request_id:requestId,run_id:run.id as number};
    if(run.status!=="completed") return {...base,request:{...status,state:"pending"}};
    const jobs=await get(`${repository}/actions/runs/${run.id}/jobs?filter=latest`,token,fetcher);
    if(jobs.total_count!==rows(jobs.jobs).length) return {...base,request:{...status,state:"unknown"}};
    const actual=rows(jobs.jobs).filter(j=>j.name==="standing_source" && j.run_id===run.id && j.run_attempt===1 && j.head_sha===run.head_sha);
    if(actual.length!==1 || actual[0].status!=="completed") return {...base,request:{...status,state:"unknown"}};
    if(run.conclusion!=="success" || actual[0].conclusion!=="success") return {...base,request:{...status,state:"unknown"}};
    const metadata=await get(`${repository}/actions/runs/${run.id}/artifacts?per_page=100`,token,fetcher);
    const artifacts=rows(metadata.artifacts).filter(a=>a.name===`jobsift-standing-source-receipt-${run.id}-1`);
    if(metadata.total_count!==rows(metadata.artifacts).length||artifacts.length!==1) return {...base,request:{...status,state:"unknown"}};
    const a=artifacts[0], origin=object(a.workflow_run);
    if(!Number.isSafeInteger(a.id)||a.expired!==false||typeof a.size_in_bytes!=="number"||a.size_in_bytes<=0||a.size_in_bytes>16384||
       typeof a.digest!=="string"||!/^sha256:[0-9a-f]{64}$/.test(a.digest)||origin.id!==run.id||origin.repository_id!==repoId||origin.head_repository_id!==repoId||origin.head_sha!==run.head_sha||origin.head_branch!=="main") return {...base,request:{...status,state:"unknown"}};
    const data=exactReceiptFile(await boundedArchive(a.id as number,token,a.digest,fetcher));
    return {...base,request:{...status,state:parseReceipt(data,run,current.scope)}};
  } catch { return {...base,request:unknown}; }
}

/** Fresh owner-side admission for a new manual dispatch. Journal CAS remains
 * the authoritative race/duplicate guard; this avoids a redundant workflow
 * when a matching original-hour run is already visible. */
export async function standingSourceDispatchAdmission(token:string, fetcher:typeof fetch=fetch):Promise<"ready"|"held"|"existing"> {
  const current=await readiness(token,fetcher);
  if(!current) return "held";
  try {
    const hour=new Date(Math.floor(Date.now()/3600000)*3600000).toISOString();
    const list=await get(`${repository}/actions/workflows/${workflow}/runs?branch=main&created=${encodeURIComponent(`>=${hour}`)}&per_page=100`,token,fetcher);
    const runs=rows(list.workflow_runs);
    if(list.total_count!==runs.length||runs.length>100) return "held";
    for(const run of runs) {
      if(run.head_sha!==current.head || run.run_attempt!==1 || run.head_branch!=="main" || run.workflow_id!==current.workflowId ||
         object(run.repository).id!==repoId || !Number.isSafeInteger(run.id)) continue;
      if(!["schedule","workflow_dispatch"].includes(String(run.event))) continue;
      const jobs=await get(`${repository}/actions/runs/${run.id}/jobs?filter=latest`,token,fetcher);
      const entries=rows(jobs.jobs);
      if(jobs.total_count!==entries.length) return "held";
      const source=entries.filter(j=>j.name==="standing_source"&&j.run_id===run.id&&j.run_attempt===1&&j.head_sha===run.head_sha);
      if(source.length===1 && source[0].status==="completed" && source[0].conclusion==="skipped") continue;
      // Any other current-hour standing job might already hold or spend the
      // reservation. Never use a missing/failed receipt as permission to retry.
      return "existing";
    }
    return "ready";
  } catch { return "held"; }
}
