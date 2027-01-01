import assert from "node:assert/strict";
import { expect, test } from "@playwright/test";
import { NextRequest } from "next/server";
import { GET } from "../app/api/control/workflows/route";
import { OWNER_COOKIE, issueOwnerSession } from "../lib/owner-auth";

test("workflow definition status requires owner authentication and returns no dispatch capability", async () => {
  const origFetch=globalThis.fetch;
  const secret=Buffer.alloc(32, 19);
  const vars={JOBSIFT_GITHUB_TOKEN:"synthetic-token",JOBSIFT_REQUIRE_OWNER_AUTH:"1",JOBSIFT_OWNER_SESSION_SECRET:secret.toString("base64url"),JOBSIFT_OWNER_ACCESS_KEY_SHA256:"0".repeat(64)};
  const names=[...Object.keys(vars),"VERCEL_ENV","VERCEL_DEPLOYMENT_ID","JOBSIFT_BACKUP_TIMER_APP"],old=names.map(name=>process.env[name]);Object.assign(process.env,vars);
  process.env.VERCEL_ENV="production";
  process.env.VERCEL_DEPLOYMENT_ID="dpl_FixtureOnly";
  delete process.env.JOBSIFT_BACKUP_TIMER_APP;
  let calls=0;
  try {
    globalThis.fetch=async (input,options) => {
      calls++;
      const match=/^https:\/\/api\.github\.com\/repos\/NicoCipher\/JobSift\/actions\/workflows\/(refresh-live-inventory\.yml|live-source-discovery\.yml|database-maintenance\.yml)$/.exec(String(input));
      assert.ok(match);assert.equal(options?.redirect,"error");
      return Response.json({id:1,path:`.github/workflows/${match[1]}`,state:"disabled_manually"});
    };
    const target="https://owner.synthetic.invalid/api/control/workflows";
    assert.equal((await GET(new NextRequest(target))).status,401);assert.equal(calls,0);
    const signed=new NextRequest(target,{headers:{cookie:`${OWNER_COOKIE}=${issueOwnerSession(secret)}`}});
    const response=await GET(signed);assert.equal(response.status,200);assert.equal(calls,3);
    const data=await response.json();assert.equal(data.data.length,3);
    assert.ok(data.data.every((row: Record<string,unknown>)=>row.state==="disabled_manually"&&Object.keys(row).length===3));
    assert.equal(Object.hasOwn(data,"control_ready"),false);assert.equal(response.headers.get("Cache-Control"),"no-store");
    assert.equal(data.backup,"verification_only");
    assert.equal(JSON.stringify(data).includes("dpl_FixtureOnly"),false);
    process.env.JOBSIFT_BACKUP_TIMER_APP="fixture-private-connection";
    const present=await (await GET(signed)).json();
    assert.equal(present.backup,"configured");assert.equal(calls,6);
    assert.equal(JSON.stringify(present).includes("fixture-private-connection"),false);
    delete process.env.JOBSIFT_BACKUP_TIMER_APP;
    delete process.env.VERCEL_DEPLOYMENT_ID;
    assert.equal((await (await GET(signed)).json()).backup,"missing");
    process.env.VERCEL_ENV="preview";
    assert.equal((await (await GET(signed)).json()).backup,"not_production");
    assert.equal(calls,12);
  } finally {
    globalThis.fetch=origFetch;names.forEach((name,i)=>{if(old[i]===undefined)delete process.env[name];else process.env[name]=old[i];});
  }
});


test("signed Settings describes backup configuration without a dispatch control",async({page},testInfo)=>{
  test.skip(process.env.NEXT_PUBLIC_JOBSIFT_OPERATOR!=="1","Runs on signed operator UI");
  const key=process.env.JOBSIFT_OWNER_TEST_KEY;
  expect(key).toMatch(/^[A-Za-z0-9_-]{43}$/);
  let backup="verification_only",unavailable=false,dispatches=0;
  await page.route("**/api/control/workflows",route=>route.fulfill({status:unavailable?503:200,
    contentType:"application/json",body:JSON.stringify(unavailable?{error:{message:"Unavailable"}}:{data:[],backup})}));
  await page.route("**/api/control/status**",route=>route.fulfill({status:200,contentType:"application/json",body:JSON.stringify({data:{control_ready:false,canonical_display_only:true,source_runtime:{ready:false,request:null},inventory:{name:"Sourcing",state:"unverified",url:"https://github.com/NicoCipher/JobSift/actions",runs:[]},delivery:{name:"Delivery",state:"unverified",url:"https://github.com/NicoCipher/JobSift/actions",runs:[]},operator_snapshot:{complete:false,truncated:true,observed_at:null,control_request_id:null,confirmed_control_request_id:null,state_error:null,run:null,profiles:[]}}})}));
  await page.route("**/api/control/dispatch**",route=>{dispatches++;return route.abort();});
  await page.setViewportSize({width:360,height:800});
  await page.goto("/");
  await page.getByLabel("Owner access key").fill(key!);await page.getByRole("button",{name:"Unlock JobSift"}).click();
  await page.getByRole("link",{name:"Settings"}).first().click();
  const panel=page.getByRole("heading",{name:"Workflow status",exact:true}).locator("..");
  await expect(panel.getByText("Verification only. Dedicated GitHub App connection missing; backup cannot start a run.",{exact:true})).toBeVisible();
  expect(await page.evaluate(()=>document.documentElement.scrollWidth)).toBeLessThanOrEqual(361);
  if(process.env.JOBSIFT_UI_EVIDENCE==="1")await panel.screenshot({path:testInfo.outputPath("backup-readiness-phone.png")});
  const refresh=panel.getByRole("button",{name:"Refresh workflow status"});
  backup="configured";await refresh.focus();await refresh.press("Enter");
  await expect(panel.getByText("Connection setting present. Backup dispatch is not verified.",{exact:true})).toBeVisible();
  unavailable=true;await refresh.click();
  await expect(panel.getByText("Configuration unknown.",{exact:true})).toBeVisible();
  expect(dispatches).toBe(0);
});
