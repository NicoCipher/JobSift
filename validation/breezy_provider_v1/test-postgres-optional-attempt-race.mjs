import assert from "node:assert/strict";
import { once } from "node:events";
import { createServer } from "node:net";
import { appendFile, mkdtemp, readFile, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import EmbeddedPostgres from "embedded-postgres";

// Starts its own temporary loopback PostgreSQL server. No external URL accepted.
const sock = createServer().listen(0, "127.0.0.1");
await once(sock, "listening");
const port = sock.address().port;
await new Promise((resolve, reject) => sock.close(err => err ? reject(err) : resolve()));
const directory = await mkdtemp(join(tmpdir(), "jobsift-optional-ats-race-"));
const pg = new EmbeddedPostgres({databaseDir: directory, user: "postgres", password: "disposable-fixture", port, persistent: false,
  onLog: () => {}, onError: (s) => console.error(s)});
let clients = [];
try {
  await pg.initialise();
  await appendFile(join(directory,"postgresql.conf"), "\nunix_socket_directories = ''\nlisten_addresses = '127.0.0.1'\n");
  await pg.start();
  clients = [pg.getPgClient(), pg.getPgClient(), pg.getPgClient()];
  await Promise.all(clients.map(c => c.connect()));
  const [a,b,observer] = clients;

  await observer.query("create table inventory_refresh_schedule_state (schedule_key text primary key,last_completed_cohort bigint)");
  await observer.query(`create table inventory_runs (run_id text primary key, plan_id text, status text, completed_at text);
    create table inventory_target_observations (run_id text references inventory_runs, target_identity text, source text, status text, primary key(run_id,target_identity));`);
  await observer.query("insert into inventory_refresh_schedule_state values ('hourly-live-inventory',500)");
  await observer.query(await readFile(new URL("./postgres-optional-attempt-candidate.sql",import.meta.url),"utf8"));
  const receipt=cohort=>({cohort,marked_completed:true,fan_in_status:"success",hpe_deferred:false});
  const reserve=(c,n,data=receipt(n))=>c.query("select * from reserve_optional_ats_attempt($1,$2,true,true)",[n,data]);
  assert.equal((await reserve(observer,500,{...receipt(500),hpe_deferred:true})).rowCount,0);
  assert.equal((await reserve(observer,501)).rowCount,0);
  assert.equal((await reserve(observer,500,{...receipt(500),fan_in_status:"partial"})).rowCount,0);
  assert.equal((await reserve(observer,500,{...receipt(500),cohort:499})).rowCount,0);
  assert.equal((await reserve(observer,500,{...receipt(500),marked_completed:false})).rowCount,0);
  await a.query("begin");
  assert.deepEqual((await reserve(a,500)).rows,[{provider:"workable",board:"flosum"}]);
  const second=reserve(b,500);
  let blocked=false;
  for(let i=0;i<80;i++){
    const r=await observer.query("select $2::integer=any(pg_blocking_pids($1::integer)) as blocked",[b.processID,a.processID]);
    if(r.rows[0].blocked){blocked=true;break;}
    await delay(20);
  }
  assert.ok(blocked,"the second runner did not wait for the real reservation lock");
  await a.query("commit");
  assert.equal((await second).rowCount,0);
  assert.deepEqual((await observer.query("select provider,board from optional_ats_attempts")).rows,[{provider:"workable",board:"flosum"}]);
  await observer.query("update inventory_refresh_schedule_state set last_completed_cohort=508");
  assert.deepEqual((await reserve(observer,508)).rows,[{provider:"breezy",board:"bitdeer"}]);
  assert.equal((await observer.query("select count(*)::int as n from optional_ats_attempts where completed_at is not null")).rows[0].n,0);
  console.log("PASS: real PostgreSQL lock grants only one optional attempt; skipped cohorts and failures do not starve Breezy.");
  const complete=(n,run)=>observer.query("select complete_optional_ats_attempt($1,$2) as confirmed",[n,run]).then(r=>r.rows[0].confirmed);
  await observer.query(`insert into inventory_runs values
    ('core','core-508','success','2026-12-12T22:40:00Z'),
    ('other','breezy-canary-508-aabbccddeeff1122','success','2026-12-12T22:40:00Z'),
    ('exact','breezy-canary-508-0011223344556677','success','2026-12-12T22:40:00Z');
   insert into inventory_target_observations values
    ('core','breezy:bitdeer','breezy','success'),('other','breezy:uvation','breezy','success'),
    ('exact','breezy:bitdeer','breezy','success');`);
  await observer.query(`insert into inventory_runs values
    ('multi','breezy-canary-508-22bbccddeeff1122','success','2026-12-12T22:40:00Z'),
    ('partial','breezy-canary-508-33bbccddeeff1122','success','2026-12-12T22:40:00Z'),
    ('wrong-source','breezy-canary-508-44bbccddeeff1122','success','2026-12-12T22:40:00Z'),
    ('uncommitted-receipt','breezy-canary-508-55bbccddeeff1122','success',null),
    ('retained-only','breezy-canary-508-66bbccddeeff1122','success','2026-12-12T22:40:00Z');
    insert into inventory_target_observations values
    ('multi','breezy:bitdeer','breezy','success'),('multi','breezy:uvation','breezy','success'),
    ('partial','breezy:bitdeer','breezy','partial'),
    ('wrong-source','breezy:bitdeer','workable','success'),
    ('uncommitted-receipt','breezy:bitdeer','breezy','success');`);
  for(const [cohort,run] of [[509,"exact"],[508,"core"],[508,"other"],[508,"missing"],
    [508,"multi"],[508,"partial"],[508,"wrong-source"],[508,"uncommitted-receipt"],[508,"retained-only"]])
    assert.equal(await complete(cohort,run),false, "False completion from "+run);
  assert.equal(await complete(508,"exact"),true);
  assert.equal(await complete(508,"exact"),true);
  assert.equal(await complete(508,"other"),false);
  assert.equal((await observer.query("select count(*)::integer as n from optional_ats_attempts where completed_at is not null")).rows[0].n,1);
  console.log("PASS: completion requires the exact committed inventory run and board; no false completion from the primary or another board.");
} finally {
  if (clients[0]) await clients[0].query("rollback").catch(()=>{});
  await Promise.allSettled(clients.map(c=>c.end()));
  await pg.stop().catch(()=>{});
  await rm(directory,{recursive:true,force:true});
}
