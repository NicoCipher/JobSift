import test from 'node:test';
import assert from 'node:assert/strict';
import { generateKeyPairSync } from 'node:crypto';
import {backupVerificationToken,backupSlot,decideBackup,runInventoryBackup} from '../../lib/inventory-backup-timer.ts';
const t=new Date('2026-12-30T17:55:00.000Z');
const now=t.getTime();
const slot='timer-20261230T1755Z';
const run=(over={})=>({id:1,event:'schedule',status:'completed',conclusion:'success',created_at:'2026-12-30T17:20:00Z',head_branch:'main',display_title:'Refresh Live Job Inventory',...over});
const h=(...runs)=>({total_count:runs.length,workflow_runs:runs});
const {privateKey}=generateKeyPairSync('rsa',{modulusLength:2048,privateKeyEncoding:{type:'pkcs8',format:'pem'},publicKeyEncoding:{type:'spki',format:'pem'}});
const env={VERCEL_ENV:'production',JOBSIFT_BACKUP_TIMER_APP:JSON.stringify({appId:'123',installationId:'456',privateKey})};
const claim=async()=>true;
const response=(value,status=200)=>new Response(value===null?null:JSON.stringify(value),{status});
function fixture(history=h(), state='active', opts={}) {
 const calls=[];
 const mock=async(url,init)=>{
  calls.push({url,method:init.method,body:init.body?JSON.parse(init.body):null});
  assert.equal(init.redirect,'error');
  if(url.includes('/access_tokens')) {assert.deepEqual(JSON.parse(init.body),{repository_ids:[1356268330],permissions:{actions:'write'}});return response({token:'fixture-token',permissions:{actions:'write'}})}
  if(url.endsWith('/installation/repositories?per_page=100')) return response(opts.scope??{total_count:1,repositories:[{id:1356268330,full_name:'NicoCipher/JobSift'}]});
  if(url.endsWith('/refresh-live-inventory.yml')) return response({path:'.github/workflows/refresh-live-inventory.yml',state});
  if(url.includes('/runs?')) return response(history);
  if(url.endsWith('/dispatches')) {if(opts.dispatchThrows)throw Error('fixture timeout');return response(null,204)}
  throw Error('unexpected request');
 };
 return {calls,mock};
}
test('only the once-hour fallback slot, no stale slot',()=>{
 assert.equal(backupSlot(t,now),slot); assert.equal(backupSlot(t,now+19*60_000),slot); assert.equal(backupSlot(t,now+20*60_000),null);
 assert.equal(backupSlot(new Date('2026-12-30T17:25Z'),now),null);assert.equal(backupSlot(t,now-1),null);
});
test('either successful primary prevents extra dispatch',()=>{assert.equal(decideBackup(slot,t,h(run())),'already-ran');assert.equal(decideBackup(slot,t,h(run({created_at:'2026-12-30T17:51Z'}))),'already-ran')});
test('running manual, scheduled or backup run prevents extra dispatch',()=>{for(const event of ['workflow_dispatch','schedule'])assert.equal(decideBackup(slot,t,h(run({event,status:'in_progress',conclusion:null}))),'inventory-running')});
test('earlier hour and failed current primary allow existing scheduled catchup',()=>{assert.equal(decideBackup(slot,t,h(run({created_at:'2026-12-30T16:55Z'}),run({conclusion:'failure'}))),null)});
test('same slot is not dispatched again even if previous attempt failed',()=>{assert.equal(decideBackup(slot,t,h(run({event:'workflow_dispatch',conclusion:'failure',display_title:`JobSift backup timer ${slot}`}))),'already-ran')});
test('incomplete history never dispatches',()=>{assert.equal(decideBackup(slot,t,{total_count:101,workflow_runs:[run()]}),'history-uncertain');assert.equal(decideBackup(slot,t,{total_count:1,workflow_runs:[{}]}),'history-uncertain')});
test('no calls in preview, missing credentials, or outside slot',async()=>{const {calls,mock}=fixture();for(const e of [{}, {...env,VERCEL_ENV:'preview'}])assert.equal(await runInventoryBackup(t,e,claim,mock,()=>now),'disabled');assert.equal(await runInventoryBackup(t,env,claim,mock,()=>now+20*60_000),'outside-slot');assert.equal(calls.length,0)});
test('disabled workflow and out-of-scope app never dispatch',async()=>{const f=fixture(h(),'disabled_manually');assert.equal(await runInventoryBackup(t,env,claim,f.mock,()=>now),'workflow-paused');assert.equal(f.calls.length,3);const bad=fixture(h(),'active',{scope:{total_count:2,repositories:[{id:1356268330,full_name:'NicoCipher/JobSift'},{id:2,full_name:'other/repo'}]}});await assert.rejects(runInventoryBackup(t,env,claim,bad.mock,()=>now),/scope invalid/);assert.equal(bad.calls.length,2)});
test('missing primary triggers only the exact existing backup workflow',async()=>{const f=fixture();assert.equal(await runInventoryBackup(t,env,claim,f.mock,()=>now),'dispatched');assert.equal(f.calls.length,5);assert.deepEqual(f.calls.at(-1).body,{ref:'main',inputs:{timer_backup:'true',timer_slot:slot}});assert.match(f.calls.at(-1).url,/\/repos\/NicoCipher\/JobSift\/actions\/workflows\/refresh-live-inventory.yml\/dispatches$/)});
test('unknown dispatch outcomes never retry',async()=>{const f=fixture(h(),'active',{dispatchThrows:true});await assert.rejects(runInventoryBackup(t,env,claim,f.mock,()=>now),/outcome unknown/);assert.equal(f.calls.filter(x=>x.url.endsWith('/dispatches')).length,1)});

// Model the hosting provider's documented atomic, retained start token. The
// dispatch stays outside that workflow; the fence itself performs no IO.
test('two simultaneous wakeups with stale GitHub history dispatch only once',async()=>{
 const seen=new Set();const f=fixture();const once=async(s)=>{assert.equal(s,slot);if(seen.has(s))return false;seen.add(s);return true};
 const invoke=()=>runInventoryBackup(t,env,once,f.mock,()=>now);
 assert.deepEqual((await Promise.all([invoke(),invoke()])).sort(),['already-claimed','dispatched']);
 assert.equal(await invoke(),'already-claimed');assert.equal(f.calls.filter(x=>x.url.endsWith('/dispatches')).length,1);
});
test('a crash/unknown response after claim leaves the slot permanently spent',async()=>{
 const seen=new Set();const f=fixture(h(),'active',{dispatchThrows:true});const once=async(s)=>{if(seen.has(s))return false;seen.add(s);return true};
 await assert.rejects(runInventoryBackup(t,env,once,f.mock,()=>now),/outcome unknown/);
 assert.equal(await runInventoryBackup(t,env,once,f.mock,()=>now),'already-claimed');assert.equal(f.calls.filter(x=>x.url.endsWith('/dispatches')).length,1);
});
test('uncertain atomic claim never submits a GitHub dispatch',async()=>{
 const f=fixture();await assert.rejects(runInventoryBackup(t,env,async()=>{throw Error('unknown claim')},f.mock,()=>now),/unknown claim/);assert.equal(f.calls.filter(x=>x.url.endsWith('/dispatches')).length,0);
});

test('disabled production verification uses a separate deployment-only token',()=>{
 const production={VERCEL_ENV:'production',VERCEL_DEPLOYMENT_ID:'dpl_abc123'};
 assert.equal(backupVerificationToken(production),'jobsift-inventory-backup-verification:dpl_abc123');
 assert.notEqual(backupVerificationToken({...production,VERCEL_DEPLOYMENT_ID:'dpl_other'}),backupVerificationToken(production));
 for(const invalid of [{},{...production,VERCEL_ENV:'preview'},{...production,JOBSIFT_BACKUP_TIMER_APP:'configured'},{...production,VERCEL_DEPLOYMENT_ID:'bad'}]) assert.equal(backupVerificationToken(invalid),null);
});
