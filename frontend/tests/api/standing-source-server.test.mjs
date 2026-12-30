import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import test from "node:test";
import { standingSourceDispatchAdmission, standingSourceReady, standingSourceStatus } from "../../lib/standing-source-server.ts";

const base="/repos/NicoCipher/JobSift", env=base+"/environments/jobsift-standing-source-runtime";
const head="a".repeat(40), scope="b".repeat(64), id="12345678-1234-4123-8123-123456789abc";
const owner=155632225, repo=1356268330, runId=33, workflowId=372329489;
const digest=b=>createHash("sha256").update(b).digest("hex");
const shaVars={
 JOBSIFT_INDEX_HCL_RUNTIME_HEAD:head,
 JOBSIFT_INDEX_HCL_RUNTIME_SOURCE_CONFIG_SHA:scope,
 JOBSIFT_INDEX_HCL_RUNTIME_BINDING_SHA:"c".repeat(64),
 JOBSIFT_INDEX_HCL_RUNTIME_ORIGINAL_SETUP_SHA:"d".repeat(64),
 JOBSIFT_INDEX_HCL_RUNTIME_RECIPIENT:"fictional-public-key",
};
const secrets=["JOBSIFT_INDEX_HCL_RUNTIME_BINDING_RECEIPT","JOBSIFT_INDEX_HCL_RUNTIME_ORIGINAL_SETUP",
  "JOBSIFT_INDEX_HCL_CONTINUATION_MANAGED_BRIEF","JOBSIFT_INDEX_JOURNAL_AEAD_KEY","JOBSIFT_INDEX_WRITER_APP_PEM"];
function zip(body) {
 const name=Buffer.from("jobsift-source-receipt.json"), local=Buffer.alloc(30), central=Buffer.alloc(46), end=Buffer.alloc(22);
 local.writeUInt32LE(0x04034b50); local.writeUInt32LE(body.length,18); local.writeUInt32LE(body.length,22); local.writeUInt16LE(name.length,26);
 central.writeUInt32LE(0x02014b50); central.writeUInt32LE(body.length,20);central.writeUInt32LE(body.length,24);central.writeUInt16LE(name.length,28);
 end.writeUInt32LE(0x06054b50);end.writeUInt16LE(1,8);end.writeUInt16LE(1,10);end.writeUInt32LE(central.length+name.length,12);end.writeUInt32LE(local.length+name.length+body.length,16);
 return Buffer.concat([local,name,body,central,name,end]);
}
function fixture(mode="valid") {
 const receipt={checkpoint_sha:"c".repeat(40),original_hour:"2026-12-29T08:00:00+00:00",run_id:mode==="wrong-receipt"?88:runId,
 source_scope_sha256:scope,state:"settled",terminal_evidence_sha256:"e".repeat(64),version:"jobsift-source-run-receipt-v1"};
 const archive=zip(Buffer.from(JSON.stringify(receipt)));
 const run={id:runId,run_attempt:1,head_branch:"main",head_sha:head,workflow_id:workflowId,event:"workflow_dispatch",
  repository:{id:repo},head_repository:{id:repo},actor:{id:owner},triggering_actor:{id:owner},status:"completed",conclusion:mode==="failed"?"failure":"success",created_at:"2026-12-29T08:12:00Z",display_title:"JobSift source control · "+id};
 const table=new Map([
  [base+"/actions/variables/JOBSIFT_RECURRING_INDEX_JOURNAL_ENABLED",{name:"JOBSIFT_RECURRING_INDEX_JOURNAL_ENABLED",value:mode==="disabled"?"false":"true"}],
  [base+"/actions/variables/JOBSIFT_NEON_TRANSFER_GUARD",{value:"true"}],
  ["/user",{id:mode==="wrong-actor"?1:owner}], [base,{id:repo,owner:{id:owner}}],
  [base+"/actions/workflows/refresh-live-inventory.yml",{id:workflowId,state:"active",path:".github/workflows/refresh-live-inventory.yml"}],
  [base+"/git/ref/heads/main",{ref:"refs/heads/main",object:{sha:head}}],
  [env,{id:32448480455,name:"jobsift-standing-source-runtime",protection_rules:[{type:"branch_policy"}],deployment_branch_policy:{protected_branches:false,custom_branch_policies:true}}],
  [env+"/deployment-branch-policies",{total_count:1,branch_policies:[{name:"main",type:"branch"}]}],
  [env+"/variables?per_page=100",{total_count:Object.keys(shaVars).length,variables:Object.entries(shaVars).map(([name,value])=>({name,value}))}],
  [env+"/secrets?per_page=100",{total_count:secrets.length,secrets:secrets.map(name=>({name}))}],
  [base+"/actions/workflows/refresh-live-inventory.yml/runs?event=workflow_dispatch&per_page=50",{workflow_runs:[run]}],
  [base+"/actions/runs/33/jobs?filter=latest",{total_count:1,jobs:[{name:"standing_source",run_id:runId,run_attempt:1,head_sha:head,status:"completed",conclusion:"success"}]}],
  [base+"/actions/runs/33/artifacts?per_page=100",{total_count:1,artifacts:[{id:44,name:"jobsift-standing-source-receipt-33-1",expired:false,size_in_bytes:archive.length,digest:"sha256:"+digest(archive),workflow_run:{id:runId,repository_id:repo,head_repository_id:repo,head_sha:head,head_branch:"main"}}]}],
 ]);
 return async url=>{
  let u=new URL(url), key=u.pathname+u.search;
  if(u.pathname===base+"/actions/workflows/refresh-live-inventory.yml/runs" && u.searchParams.has("created")) {
    const matching=u.searchParams.get("event")==="workflow_dispatch"?[run]:mode==="existing"?[run]:[];
    return Response.json({total_count:matching.length,workflow_runs:matching});
  }
  if(key===base+"/actions/artifacts/44/zip") return new Response(archive);
  return table.has(key)?Response.json(table.get(key)):new Response("",{status:404});
 };
}
test("Standing readiness requires the actual owner and enabled protected source scope",async()=>{
 assert.equal(await standingSourceReady("fixture",fixture()),true);
 assert.equal(await standingSourceReady("fixture",fixture("disabled")),false);
 assert.equal(await standingSourceReady("fixture",fixture("wrong-actor")),false);
});
test("Matching source-only request is settled only by authentic bound receipt, not generic run success",async()=>{
 assert.deepEqual(await standingSourceStatus("fixture",id,fixture()),{ready:true,request:{request_id:id,run_id:runId,state:"settled"}});
 assert.equal((await standingSourceStatus("fixture",id,fixture("wrong-receipt"))).request.state,"unknown");
 assert.equal((await standingSourceStatus("fixture",id,fixture("failed"))).request.state,"unknown");
});

test("Manual source admission holds an already visible hour rather than re-dispatching",async()=>{
 assert.equal(await standingSourceDispatchAdmission("fixture",fixture()),"ready");
 assert.equal(await standingSourceDispatchAdmission("fixture",fixture("existing")),"existing");
 assert.equal(await standingSourceDispatchAdmission("fixture",fixture("disabled")),"held");
});
