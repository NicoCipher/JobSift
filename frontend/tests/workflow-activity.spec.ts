import { expect, test } from "@playwright/test";
import { NextRequest } from "next/server";
import { chooseRecentRun, projectActivity, scheduledRunInRecentHistory, terminalRunAge, type ActivityFeed } from "../lib/workflow-activity";
import { GET } from "../app/api/control/activity/route";
import { issueOwnerSession, OWNER_COOKIE } from "../lib/owner-auth";

const start="2026-12-31T08:37:00Z";
const end="2026-12-31T08:45:00Z";
const baseRun={id:101,run_attempt:1,run_number:200,head_branch:"main",event:"schedule",status:"completed",conclusion:"failure",created_at:start,updated_at:end,display_title:"DO NOT RETURN arbitrary private metadata"};
const parsed=()=>{const r=chooseRecentRun({total_count:1,workflow_runs:[baseRun]});if(!r||r==="none")throw Error("fixture");return r;};
const step=(name:string,status="completed",conclusion:string|null="success")=>({name,status,conclusion});
const job=(id:number,name:string,steps:unknown[],status="completed",conclusion:string|null="success")=>({id,name,run_id:101,run_attempt:1,status,conclusion,steps});
const steps=(jobs:unknown[])=>({jobs,total_count:jobs.length});

test("terminal run age uses checked metadata, not execution start or live clock",()=>{
  const run=projectActivity("inventory",parsed(),steps([]));
  expect(terminalRunAge(run,end)).toBe("8 minutes");
  expect(terminalRunAge(run,"2026-12-31T11:50:00Z")).toBe("3 hours");
  expect(terminalRunAge(run,"2027-01-01T08:37:00Z")).toBe("1 day");
  expect(terminalRunAge({...run,updatedAt:start},start)).toBe("less than a minute");
  expect(terminalRunAge({...run,updatedAt:start},"2026-12-31T08:37:59Z")).toBe("less than a minute");
  expect(terminalRunAge({...run,updatedAt:start},"2026-12-31T08:38:00Z")).toBe("1 minute");
  expect(terminalRunAge(run,"2026-12-31T09:37:00Z")).toBe("1 hour");
  expect(terminalRunAge(run,"2027-01-02T08:37:00Z")).toBe("2 days");
  expect(terminalRunAge({...run,startedAt:"2026-12-31T09:00:00Z",updatedAt:"2026-12-31T09:01:00Z"},end)).toBeNull();
  for(const state of ["queued","running","waiting","unknown"] as const)
    expect(terminalRunAge({...run,state},end)).toBeNull();
  for(const stamp of [undefined,"invalid","2026-12-31T08:36:00Z","2026-12-31T08:40:00Z"])
    expect(terminalRunAge(run,stamp)).toBeNull();
  expect(terminalRunAge({...run,startedAt:"invalid"},end)).toBeNull();
  expect(terminalRunAge({...run,updatedAt:"2026-12-31T08:36:00Z"},end)).toBeNull();
});

test("run trigger preserves only the supported GitHub event",()=>{
  for (const event of ["schedule","workflow_dispatch"] as const) {
    const run=chooseRecentRun({total_count:1,workflow_runs:[{...baseRun,event}]});
    if (!run || run==="none") throw Error("fixture");
    expect(projectActivity("inventory",run,steps([])).trigger).toBe(event);
    expect(projectActivity("discovery",run,{}).trigger).toBe(event);
  }
  expect(chooseRecentRun({total_count:1,workflow_runs:[{...baseRun,event:"pull_request"}]})).toBeNull();
  expect(chooseRecentRun({total_count:1,workflow_runs:[{...baseRun,event:undefined}]})).toBeNull();
});

test("scheduled history survives a later manual request without additional reads",()=>{
  const scheduled={...baseRun,run_number:204,created_at:"2026-12-31T03:51:00Z",updated_at:"2026-12-31T04:00:00Z",conclusion:"success"};
  const manual={...baseRun,id:102,run_number:205,event:"workflow_dispatch",status:"in_progress",conclusion:null};
  const payload={total_count:2,workflow_runs:[manual,scheduled]};
  expect(chooseRecentRun(payload)).toMatchObject({number:205,trigger:"workflow_dispatch"});
  expect(scheduledRunInRecentHistory(payload)).toEqual({state:"reported",number:204,createdAt:scheduled.created_at,runState:"complete"});
  expect(scheduledRunInRecentHistory({total_count:25,workflow_runs:[manual]})).toEqual({state:"not_in_recent",checkedRuns:1});
  expect(scheduledRunInRecentHistory({total_count:0,workflow_runs:[]})).toEqual({state:"not_in_recent",checkedRuns:0});
  expect(scheduledRunInRecentHistory({total_count:2,workflow_runs:[manual,{...scheduled,id:102}]})).toEqual({state:"unavailable"});
  expect(scheduledRunInRecentHistory({total_count:2,workflow_runs:[manual,{...scheduled,head_branch:"other"}]})).toEqual({state:"unavailable"});
  expect(scheduledRunInRecentHistory({total_count:2,workflow_runs:[manual,{...scheduled,created_at:"bad"}]})).toEqual({state:"unavailable"});
  const olderActive={...scheduled,id:103,run_number:203,status:"in_progress",conclusion:null,created_at:"2026-12-30T04:00:00Z"};
  expect(scheduledRunInRecentHistory({total_count:3,workflow_runs:[manual,olderActive,scheduled]})).toMatchObject({number:204});
});

test("project failure at persistence without inventing Sheet delivery",()=>{
  const j=[job(1,"plan",[step("Build rotating refresh cohort")]),
    job(2,"collect (ashby-001, ashby)",[step("Collect ashby-001")]),
    job(3,"collect (greenhouse-005, greenhouse)",[step("Collect greenhouse-005")]),
    job(4,"persist-and-deliver",[step("Persist shared inventory","completed","failure"),step("Deliver to active client profiles","completed","skipped")],"completed","failure")];
  const feed=projectActivity("inventory",parsed(),steps(j));
  expect(feed.stages).toEqual([{key:"plan",state:"complete"},{key:"search",state:"complete",reported:{finished:2,total:2},providers:[{provider:"ashby",total:1,ended:1,failed:0,stopped:0,skipped:0,unknown:0},{provider:"greenhouse",total:1,ended:1,failed:0,stopped:0,skipped:0,unknown:0}]},{key:"save",state:"failed"},{key:"deliver",state:"skipped"}]);
  expect(feed.url).toBe("https://github.com/NicoCipher/JobSift/actions/runs/101/attempts/1");
  expect(JSON.stringify(feed)).not.toContain("ashby-001");
});

test("queued, incomplete, source-only and discovery-only states are distinct",()=>{
  const selected=chooseRecentRun({total_count:2,workflow_runs:[{...baseRun,id:102,run_number:201,status:"queued",conclusion:null},{...baseRun,status:"in_progress",conclusion:null}]});
  expect(selected).toMatchObject({id:101,state:"running"});
  expect(projectActivity("inventory",parsed(),{total_count:101,jobs:[]}).stages.every(x=>x.state==="unknown")).toBe(true);
  const source=projectActivity("inventory",parsed(),steps([job(1,"plan",[],"completed","skipped"),job(2,"standing_source",[step("Run the one counted source-only hour (no Neon or Sheet)")])]));
  expect(source.mode).toBe("protected-search");expect(source.stages).toHaveLength(1);
  const prepared=projectActivity("inventory",parsed(),steps([job(1,"plan",[step("Build rotating refresh cohort","completed","skipped")]),job(2,"persist-and-deliver",[],"completed","skipped"),job(3,"consume-prepared-auto-proof",[step("Consume exact previously prepared automatic proof receipts")])]));
  expect(prepared.mode).toBe("prepared-delivery");expect(prepared.stages).toEqual([{key:"prepared-delivery",state:"complete"}]);
  expect(projectActivity("inventory",parsed(),steps([job(1,"standing_source",[]),job(2,"scheduled-delivery",[])])).mode).toBe("unknown");
  expect(projectActivity("inventory",parsed(),steps([job(1,"plan",[]),job(2,"plan",[])])).metadataComplete).toBe(false);
  const publicOnly=projectActivity("discovery",parsed(),steps([job(1,"discover-and-admit",[],"completed","skipped"),job(2,"public-board-discovery",[step("Discover public boards without database or index credentials")])]));
  expect(publicOnly.mode).toBe("public-only");
  expect(chooseRecentRun({total_count:0,workflow_runs:[]})).toBe("none");
  expect(chooseRecentRun({total_count:2,workflow_runs:[]})).toBe(null);
  expect(chooseRecentRun({total_count:1,workflow_runs:[{...baseRun,head_branch:"bad-branch"}]})).toBe(null);
  expect(projectActivity("inventory",parsed(),steps([{...job(1,"plan",[]),run_attempt:2}])).metadataComplete).toBe(false);
});

test("named provider batches reflect exact outcomes without treating other ATSs as inactive",()=>{
  const matrix=[job(1,"plan",[step("Build rotating refresh cohort")]),
    job(2,"collect (ashby-001, ashby)",[step("Collect ashby-001")]),
    job(3,"collect (ashby-002, ashby)",[],"completed","failure"),
    job(4,"collect (workday-001, workday)",[step("Collect workday-001","in_progress",null)],"in_progress",null),
    job(5,"collect (lever-001, lever)",[],"completed","skipped"),
    job(6,"collect (gem-001, gem)",[step("Collect other-shard")])];
  const stage=projectActivity("inventory",parsed(),steps(matrix)).stages[1];
  expect(stage.state).toBe("running");expect(stage.reported).toBeUndefined();
  expect(stage.providers).toMatchObject([{provider:"ashby",total:2,ended:2,failed:1},
    {provider:"gem",total:1,ended:0,unknown:1},{provider:"lever",total:1,ended:1,skipped:1},{provider:"workday",total:1,ended:0}]);
  expect(JSON.stringify(stage)).not.toContain("ashby-001");
  expect(projectActivity("inventory",parsed(),{jobs:matrix.slice(0,2),total_count:matrix.length}).stages[1].providers).toBeUndefined();
  expect(projectActivity("inventory",parsed(),steps([...matrix,job(7,"collect",[],"queued",null)])).stages[1].providers).toBeUndefined();
  expect(projectActivity("inventory",parsed(),steps([...matrix,job(7,"collect (x-001, unrecognized)",[])])).stages[1]).toEqual({key:"search",state:"unknown"});
  expect(projectActivity("inventory",parsed(),steps([...matrix,job(7,"collect (ashby-001, lever)",[step("Collect ashby-001")])])).stages[1]).toEqual({key:"search",state:"unknown"});
  expect(projectActivity("inventory",parsed(),steps([matrix[0],job(7,"collect (ashby-001, lever)",[step("Collect ashby-001")])])).stages[1]).toEqual({key:"search",state:"unknown"});
  expect(projectActivity("inventory",parsed(),steps([matrix[0],job(7,"collect (lever-abc, lever)",[step("Collect lever-abc")])])).stages[1]).toEqual({key:"search",state:"unknown"});
});

test("activity route requires owner and uses only four fixed metadata GETs",async()=>{
  const oldFetch=globalThis.fetch;
  const names=["JOBSIFT_GITHUB_TOKEN","JOBSIFT_REQUIRE_OWNER_AUTH","JOBSIFT_OWNER_SESSION_SECRET","JOBSIFT_OWNER_ACCESS_KEY_SHA256"] as const;
  const old=names.map(name=>process.env[name]);
  const secret=Buffer.alloc(32,37);
  process.env.JOBSIFT_GITHUB_TOKEN="fixture-read-token";
  process.env.JOBSIFT_REQUIRE_OWNER_AUTH="1";
  process.env.JOBSIFT_OWNER_SESSION_SECRET=secret.toString("base64url");
  process.env.JOBSIFT_OWNER_ACCESS_KEY_SHA256="0".repeat(64);
  const urls:string[]=[];
  globalThis.fetch=async(input,init)=>{
    urls.push(String(input));expect(init?.method??"GET").toBe("GET");
    expect(new Headers(init?.headers).get("Authorization")).toBe("Bearer fixture-read-token");
    const url=String(input);
    if(url.includes("/workflows/"))return Response.json({total_count:1,workflow_runs:[baseRun]});
    if(url.includes("/runs/101/attempts/1/jobs?per_page=100"))return Response.json(steps([job(1,"plan",[step("Build rotating refresh cohort")])]));
    throw Error("Unexpected read");
  };
  try {
    const url="http://localhost:3000/api/control/activity";
    expect((await GET(new NextRequest(url))).status).toBe(401);expect(urls).toHaveLength(0);
    const request=new NextRequest(url,{headers:{cookie:OWNER_COOKIE+"="+issueOwnerSession(secret)}});
    delete process.env.JOBSIFT_GITHUB_TOKEN;
    const unavailable=await GET(request);expect((await unavailable.json()).data.inventory.state).toBe("unavailable");expect(urls).toHaveLength(0);
    process.env.JOBSIFT_GITHUB_TOKEN="fixture-read-token";
    const response=await GET(request);expect(response.status).toBe(200);expect(response.headers.get("Cache-Control")).toBe("no-store");
    const result=await response.json();expect(result.data.inventory.run.number).toBe(200);expect(result.data.inventory.scheduledHistory).toEqual({state:"reported",number:200,createdAt:start,runState:"failed"});expect(urls).toHaveLength(4);
    expect(urls.every(u=>u.startsWith("https://api.github.com/repos/NicoCipher/JobSift/actions/")&&!u.includes("logs"))).toBe(true);
    const rendered=JSON.stringify(result);expect(rendered).not.toContain("fixture-read-token");expect(rendered).not.toContain("control_ready");expect(rendered).not.toContain("arbitrary private metadata");
    await GET(request);expect(urls).toHaveLength(4);
  } finally {globalThis.fetch=oldFetch;names.forEach((name,i)=>old[i]===undefined?delete process.env[name]:process.env[name]=old[i]);}
});

test("signed mobile Home shows pipeline failure while client controls stay locked",async({page},testInfo)=>{
  test.skip(process.env.NEXT_PUBLIC_JOBSIFT_OPERATOR!=="1","Runs on signed operator UI");
  const key=process.env.JOBSIFT_OWNER_TEST_KEY;
  expect(key).toMatch(/^[A-Za-z0-9_-]{43}$/);
  const discovery=projectActivity("discovery",{...parsed(),number:213},steps([job(5,"discover-and-admit",[step("Discover and health-gate ATS targets")])]));
  const inventory=projectActivity("inventory",{...parsed(),trigger:"workflow_dispatch"},steps([job(1,"plan",[step("Build rotating refresh cohort")]),job(2,"collect (ashby-001, ashby)",[step("Collect ashby-001")]),job(3,"persist-and-deliver",[step("Persist shared inventory","completed","failure"),step("Deliver to active client profiles","completed","skipped")],"completed","failure")]));
  const data:ActivityFeed={checkedAt:"2026-12-31T11:50:00Z",discovery:{state:"reported",run:{...discovery,state:"complete"}},inventory:{state:"reported",run:inventory,scheduledHistory:{state:"reported",number:199,createdAt:"2026-12-31T03:51:00Z",runState:"complete"}},refreshAfterSeconds:60};
  let dispatches=0;let unavailable=false;let active=true;let emptyLanes=false;
  const activeInventory={...inventory,state:"running" as const,stages:[{key:"plan",state:"complete" as const},{key:"search",state:"running" as const,reported:{finished:1,total:2}},{key:"save",state:"waiting" as const},{key:"deliver",state:"waiting" as const}]};
  await page.route("**/api/control/activity",route=>route.fulfill({status:unavailable?503:200,contentType:"application/json",body:JSON.stringify(unavailable?{error:{message:"Unavailable"}}:{data:emptyLanes?{...data,discovery:{state:"none"},inventory:{state:"unavailable"}}:active?{...data,inventory:{...data.inventory,state:"reported",run:activeInventory}}:data})}));
  await page.route("**/api/control/status**",route=>route.fulfill({status:200,contentType:"application/json",body:JSON.stringify({data:{control_ready:false,canonical_display_only:true,source_runtime:{ready:false,request:null},inventory:{name:"Sourcing",state:"unverified",url:"https://github.com/NicoCipher/JobSift/actions",runs:[]},delivery:{name:"Delivery",state:"unverified",url:"https://github.com/NicoCipher/JobSift/actions",runs:[]},operator_snapshot:{complete:false,truncated:true,observed_at:null,control_request_id:null,confirmed_control_request_id:null,state_error:null,run:null,profiles:[]}}})}));
  await page.route("**/api/control/dispatch**",route=>{dispatches++;return route.abort();});
  await page.setViewportSize({width:360,height:800});await page.clock.install();await page.goto("/");
  await page.getByLabel("Owner access key").fill(key!);await page.getByRole("button",{name:"Unlock JobSift"}).click();
  const panel=page.getByRole("region",{name:"JobSift activity"});
  await expect(panel).toHaveCount(1);
  const discoveryHistory=panel.getByRole("link",{name:"Discovery history",exact:true});
  const inventoryHistory=panel.getByRole("link",{name:"Inventory history",exact:true});
  await expect(discoveryHistory).toHaveAttribute("href","https://github.com/NicoCipher/JobSift/actions/workflows/live-source-discovery.yml");
  await expect(inventoryHistory).toHaveAttribute("href","https://github.com/NicoCipher/JobSift/actions/workflows/refresh-live-inventory.yml");
  expect(await panel.evaluate(el=>Boolean(el.compareDocumentPosition(document.querySelector(".operator-driving-home")!) & Node.DOCUMENT_POSITION_FOLLOWING))).toBe(true);
  await expect(panel.getByText("Search employer boards in progress")).toBeVisible();
  await expect(panel.getByText("Scheduled run",{exact:true})).toHaveCount(1);
  await expect(panel.getByText("Requested separately",{exact:true})).toHaveCount(1);
  await expect(panel.getByText(/Latest scheduled run reported: #199/)).toBeVisible();
  await expect(panel.getByText("1 of 2 reported batches finished")).toBeVisible();
  const elapsed=panel.getByText("Run created 3 hours before last check. No active run reported then.",{exact:true});
  await expect(elapsed).toHaveCount(1);
  active=false;await page.clock.fastForward(61_000);
  await expect(panel.getByText("Stopped at: Save inventory")).toBeVisible();
  await expect(elapsed).toHaveCount(2);
  await expect(panel.getByText("Requested separately",{exact:true})).toBeVisible();
  await expect(panel.getByText(/Latest scheduled run reported: #199/)).toBeVisible();
  await expect(panel.getByText("Verify & deliver to Sheets")).toBeVisible();
  await expect(panel.getByRole("list",{name:"Reported search batches by ATS"}).getByText("Ashby",{exact:true})).toBeVisible();
  await expect(panel.getByText("1 ATS platform reported in this run · batches ended",{exact:true})).toBeVisible();
  await expect(panel.getByText("Finished",{exact:true}).first()).toBeVisible();
  await expect(panel.getByText("Skipped",{exact:true})).toBeVisible();
  await expect(page.getByRole("heading",{name:"Manual controls unavailable"})).toBeVisible();
  expect(await page.evaluate(()=>document.documentElement.scrollWidth)).toBeLessThanOrEqual(361);
  if(process.env.JOBSIFT_UI_EVIDENCE==="1")await panel.screenshot({path:testInfo.outputPath("job-activity-phone.png")});
  unavailable=true;const refresh=panel.getByRole("button",{name:"Refresh activity"});
  expect((await refresh.boundingBox())?.height??0).toBeGreaterThanOrEqual(44);await refresh.focus();await refresh.press("Enter");
  await expect(panel.getByText(/Refresh failed. Showing the report checked/)).toBeVisible();
  await expect(elapsed).toHaveCount(0);
  await expect(panel.getByText("Stopped at: Save inventory")).toBeVisible();
  await page.setViewportSize({width:1440,height:900});
  if(process.env.JOBSIFT_UI_EVIDENCE==="1")await page.screenshot({path:testInfo.outputPath("job-activity-desktop.png"),fullPage:true});
  unavailable=false;
  await page.getByRole("link",{name:"Settings"}).first().click();
  await page.getByRole("combobox",{name:"Theme",exact:true}).selectOption("light");
  await page.getByRole("navigation",{name:"Primary navigation"}).getByRole("link",{name:"Home"}).click();
  await expect(page.locator("html")).toHaveAttribute("data-theme","light");
  await expect(page.getByRole("region",{name:"JobSift activity"}).getByText("Stopped at: Save inventory")).toBeVisible();
  if(process.env.JOBSIFT_UI_EVIDENCE==="1")await page.getByRole("region",{name:"JobSift activity"}).screenshot({path:testInfo.outputPath("job-activity-light.png")});
  emptyLanes=true;await page.setViewportSize({width:360,height:800});
  await page.getByRole("button",{name:"Refresh activity"}).click();
  await expect(panel.getByText("No recent runs reported.",{exact:true})).toBeVisible();
  await expect(panel.getByText("Activity is temporarily unavailable.",{exact:true})).toBeVisible();
  await expect(discoveryHistory).toBeVisible();await expect(inventoryHistory).toBeVisible();
  await expect(panel.getByRole("link",{name:"Details",exact:true})).toHaveCount(0);
  expect(await page.evaluate(()=>document.documentElement.scrollWidth)).toBeLessThanOrEqual(361);
  expect(dispatches).toBe(0);
});
