import assert from "node:assert/strict";
import { test } from "@playwright/test";
import { NextRequest } from "next/server";
import { GET } from "../app/api/control/workflows/route";
import { OWNER_COOKIE, issueOwnerSession } from "../lib/owner-auth";

test("workflow definition status requires owner authentication and returns no dispatch capability", async () => {
  const origFetch=globalThis.fetch;
  const secret=Buffer.alloc(32, 19);
  const vars={JOBSIFT_GITHUB_TOKEN:"synthetic-token",JOBSIFT_REQUIRE_OWNER_AUTH:"1",JOBSIFT_OWNER_SESSION_SECRET:secret.toString("base64url"),JOBSIFT_OWNER_ACCESS_KEY_SHA256:"0".repeat(64)};
  const names=Object.keys(vars),old=names.map(name=>process.env[name]);Object.assign(process.env,vars);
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
  } finally {
    globalThis.fetch=origFetch;names.forEach((name,i)=>{if(old[i]===undefined)delete process.env[name];else process.env[name]=old[i];});
  }
});
