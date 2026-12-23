import { createCipheriv } from "node:crypto";
import { expect, test } from "@playwright/test";
import { NextRequest } from "next/server";
import { GET } from "../app/api/control/review/route";
import { issueOwnerSession, OWNER_COOKIE } from "../lib/owner-auth";

const requestId = "01234567-89ab-4cde-8fab-0123456789ab";
const otherRequest = "01234567-89ab-4cde-8fab-0123456789ac";
const key = Buffer.alloc(32, 31);
const payload = {
  schema_version: "operator-review-v1",
  profile_id: "0123456789abcdef",
  operator_managed: true,
  batch_id: "01234567-89ab-5cde-8fab-0123456789ab",
  generation_id: requestId,
  selected_count: 1,
  requested_quota: 10,
  safe_to_release: true,
  items: [{
    ordinal: 1,
    title: "Software Engineer",
    company: "Fixture employer",
    application_link: "https://example.net/private-review-lead",
    evidence_verified: true,
    release_ready: true,
  }],
};

function makeLog(id = requestId) {
  const iv = Buffer.alloc(12, 8);
  const cipher = createCipheriv("aes-256-gcm", key, iv);
  cipher.setAAD(Buffer.from("jobsift-client-review-v1:" + id));
  const data = Buffer.concat([cipher.update(JSON.stringify(payload)), cipher.final()]);
  const encoded = ["v1", ...[iv, data, cipher.getAuthTag()].map(value => value.toString("base64url"))].join(".");
  const chunks = [encoded.slice(0, 50), encoded.slice(50)];
  return chunks.map((chunk, i) => "2026-12-23T09:13:35.000Z " +
    `JOBSIFT_SEALED_REVIEW=${requestId}:${i + 1}/${chunks.length}:${chunk}`).join("\n");
}

test("only the owner can read authenticated Review evidence; legacy or replayed output is never returned", async () => {
  const existingFetch = globalThis.fetch;
  const names = ["JOBSIFT_GITHUB_TOKEN", "JOBSIFT_PROVISIONING_KEY", "JOBSIFT_REQUIRE_OWNER_AUTH",
    "JOBSIFT_OWNER_SESSION_SECRET", "JOBSIFT_OWNER_ACCESS_KEY_SHA256"] as const;
  const previous = names.map(name => process.env[name]);
  const ownerSecret = Buffer.alloc(32, 42);
  process.env.JOBSIFT_GITHUB_TOKEN = "fixture-token";
  process.env.JOBSIFT_PROVISIONING_KEY = key.toString("base64url");
  process.env.JOBSIFT_REQUIRE_OWNER_AUTH = "1";
  process.env.JOBSIFT_OWNER_SESSION_SECRET = ownerSecret.toString("base64url");
  process.env.JOBSIFT_OWNER_ACCESS_KEY_SHA256 = "0".repeat(64);
  let log = makeLog();
  let fetched = 0;
  globalThis.fetch = async (input) => {
    fetched += 1;
    const url = String(input);
    if (url.includes("/client-review-batch.yml/runs?")) {
      return Response.json({ workflow_runs: [{
        id: 1, display_title: "Review client batch · " + requestId, status: "completed", conclusion: "success",
      }] });
    }
    if (url.includes("/actions/runs/1/jobs?")) return Response.json({ jobs: [{ id: 2, name: "review" }] });
    if (url.endsWith("/actions/jobs/2/logs")) return new Response(log);
    throw new Error("Unexpected GitHub route");
  };

  const route = "http://localhost:3000/api/control/review?control_request_id=" + requestId;
  const owned = () => new NextRequest(route, { headers: {
    cookie: OWNER_COOKIE + "=" + issueOwnerSession(ownerSecret),
  } });
  try {
    expect((await GET(new NextRequest(route))).status).toBe(401);
    expect(fetched).toBe(0);
    const success = await GET(owned());
    expect(success.status).toBe(200);
    expect(success.headers.get("cache-control")).toBe("no-store");
    expect((await success.json()).data.review.items[0].application_link).toBe(payload.items[0].application_link);

    for (const invalid of [
      "JOBSIFT_REVIEW_STATE=" + JSON.stringify(payload),
      makeLog(otherRequest),
      makeLog().split("\n")[0],
      makeLog().replace(":2/2:", ":1/2:"),
    ]) {
      log = invalid;
      const rejected = await GET(owned());
      expect(rejected.status).toBe(502);
      expect(await rejected.text()).not.toContain(payload.items[0].application_link);
    }
    const beforeMissingKey = fetched;
    delete process.env.JOBSIFT_PROVISIONING_KEY;
    expect((await GET(owned())).status).toBe(503);
    expect(fetched).toBe(beforeMissingKey);
  } finally {
    globalThis.fetch = existingFetch;
    names.forEach((name, index) => {
      if (previous[index] === undefined) delete process.env[name];
      else process.env[name] = previous[index];
    });
  }
});
