import { expect,test } from "@playwright/test";
import { ownerOverview,ownerRunStages } from "../lib/owner-overview";
import { GET } from "../app/api/owner/overview/route";
import { NextRequest } from "next/server";

test("overview shows reported counts, but drops control tokens and hidden profiles",()=>{
  const payload={data:{operator_snapshot:{complete:true,truncated:false,observed_at:"2026-12-17T14:56:00Z",profiles:[
    {profile_id:"abc",delivered_today:0,daily_quota:20,sheet_status:"ready",sheet_handle:"opaque",control_capability:"do-not-send"},
    {client_name:"Training project",delivered_today:null,profile_status:"paused"},
  ]},inventory:{runs:[{id:42,run_number:187,event:"schedule",status:"completed",conclusion:"success",url:"https://example.invalid"}]}}};
  const view=ownerOverview(payload,[{profile_id:"abc",client_name:"First client",destination_name:"US jobs"}]);
  const wire=JSON.stringify(view);
  expect(view.clients[0]).toMatchObject({name:"First client",delivered:0,destination:"US jobs",sheetReady:true});
  expect(view.clients[1].delivered).toBeNull();
  expect(wire).not.toContain("do-not-send");
  expect(wire).not.toContain("opaque");
  expect(wire).not.toContain("example.invalid");
  expect(view.latestRun).toMatchObject({number:187,state:"success"});
});

test("run stages distinguish collection gaps and a failure before delivery",()=>{
  const jobs={total_count:104,jobs:[
    {name:"plan",status:"completed",conclusion:"success"},
    {name:"collect (2)",status:"completed",conclusion:"success"},
    {name:"persist-and-deliver",steps:[
      {name:"Persist shared inventory",status:"completed",conclusion:"success"},
      {name:"Configure Google credentials",status:"completed",conclusion:"failure"},
      {name:"Deliver to active client profiles",status:"completed",conclusion:"skipped"},
    ]},
  ]};
  const stages=ownerRunStages(jobs);
  expect(stages.map(x=>x.state)).toEqual(["success","unverified","success","failure","skipped"]);
});

test("private overview refuses unsigned access even without ordinary dev authentication", async()=>{
  const r=await GET(new NextRequest("http://127.0.0.1:3000/api/owner/overview"));
  expect([401,503]).toContain(r.status);
  expect(r.headers.get("Cache-Control")).toBe("private, no-store");
});
