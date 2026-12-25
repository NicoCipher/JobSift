import { createCipheriv } from "node:crypto";
import { expect, test } from "@playwright/test";
import { NextRequest } from "next/server";
import { GET, POST } from "../app/api/control/review/route";
import { issueOwnerSession, OWNER_COOKIE } from "../lib/owner-auth";
import { issueOperatorCapability } from "../lib/operator-capability";

const profile = "0123456789abcdef";
const other = "fedcba9876543210";
const applicantLink = "https://jobs.ashbyhq.com/fixture/01234567-89ab-4cde-8fab-0123456789ab";
const workableLink = "https://apply.workable.com/flosum/j/WORKABLE001";
const gemLink = "https://jobs.gem.com/gem-fixture/post_001";
const pinpointLink = "https://fixture.pinpointhq.com/en/postings/01234567-89ab-4cde-8fab-0123456789ab";
const teamtailorLink = "https://fixture.teamtailor.com/jobs/123456-software-engineer";
const personioLink = "https://fixture.jobs.personio.de/job/1234567?language=en";
const breezyLink = "https://fixture.breezy.hr/p/0a68003e12a0-software-engineer";
const domain = "http://127.0.0.1:3000";
const capKey = Buffer.alloc(32, 85).toString("base64url");
const githubToken = "no-network-fixture";
const key = Buffer.alloc(32, 31);

function fakeGitHub() {
  let requestId = "";
  let profileId = profile;
  let reads = 0;
  let expired = false;
  let exactWorkableLink = workableLink;
  let exactGemLink: string | null = null;
  let exactPinpointLink: string | null = null;
  let exactTeamtailorLink: string | null = null;
  let exactBreezyLink: string | null = null;
  let exactPersonioLink: string | null = null;
  return {
    get reads() { return reads; },
    get requestId() { return requestId; },
    set profile(value: string) { profileId = value; },
    set expired(value: boolean) { expired = value; },
    set workableUrl(value: string) { exactWorkableLink = value; },
    set gemUrl(value: string | null) { exactGemLink = value; },
    set pinpointUrl(value: string | null) { exactPinpointLink = value; },
    set teamtailorUrl(value: string | null) { exactTeamtailorLink = value; },
    set breezyUrl(value: string | null) { exactBreezyLink = value; },
    set personioUrl(value: string | null) { exactPersonioLink = value; },
    fetch: async (input: RequestInfo | URL, init?: RequestInit) => {
      reads++;
      const url = String(input);
      if (url.endsWith("/client-review-batch.yml/dispatches")) {
        const body = JSON.parse(String(init?.body));
        expect(body.inputs).toMatchObject({ profile_id: profile, evidence_kind: "deferred" });
        expect(body.inputs.batch_id).toBeUndefined();
        requestId = body.inputs.control_request_id;
        return new Response(null, { status: 204 });
      }
      if (url.includes("/client-review-batch.yml/runs?")) {
        return Response.json({ workflow_runs: [{
          id: 1, display_title: "Review client batch · " + requestId, status: "completed", conclusion: "success",
        }] });
      }
      if (url.includes("/actions/runs/1/jobs?")) return Response.json({ jobs: [{ id: 2, name: "review" }] });
      if (url.endsWith("/actions/jobs/2/logs")) {
        const payload = {
          schema_version: "operator-deferred-review-v1", profile_id: profileId,
          items: [{
            title: "Fixture Software Engineer", company: "Fixture Employer",
            application_link: applicantLink, expires_at: new Date(Date.now() + (expired ? -10 : 600_000)).toISOString(),
            release_ready: true, posted_at: "should-never-return",
          }, {
            title: "Workable Software Engineer", company: "Workable account: flosum",
            application_link: exactWorkableLink,
            expires_at: new Date(Date.now() + (expired ? -10 : 600_000)).toISOString(),
          }, ...(exactGemLink === null ? [] : [{
            title: "Gem Software Engineer", company: "Gem account: gem-fixture",
            application_link: exactGemLink, expires_at: new Date(Date.now() + 600_000).toISOString(),
          }]), ...(exactPinpointLink === null ? [] : [{
            title: "Pinpoint Software Engineer", company: "Pinpoint account: fixture",
            application_link: exactPinpointLink, expires_at: new Date(Date.now() + 600_000).toISOString(),
          }]), ...(exactTeamtailorLink === null ? [] : [{
            title: "Teamtailor Software Engineer", company: "Teamtailor account: fixture",
            application_link: exactTeamtailorLink, expires_at: new Date(Date.now() + 600_000).toISOString(),
          }]), ...(exactBreezyLink === null ? [] : [{
            title: "Breezy Software Engineer", company: "Breezy account: fixture",
            application_link: exactBreezyLink, expires_at: new Date(Date.now() + 600_000).toISOString(),
          }]), ...(exactPersonioLink === null ? [] : [{
            title: "Personio Software Engineer", company: "Fixture Employer",
            application_link: exactPersonioLink, expires_at: new Date(Date.now() + 600_000).toISOString(),
          }])],
        };
        const nonce = Buffer.alloc(12, 8);
        const cipher = createCipheriv("aes-256-gcm", key, nonce);
        cipher.setAAD(Buffer.from("jobsift-client-deferred-review-v1:" + requestId));
        const cipherText = Buffer.concat([cipher.update(JSON.stringify(payload)), cipher.final()]);
        const envelope = ["v1", ...[nonce, cipherText, cipher.getAuthTag()].map(value => value.toString("base64url"))].join(".");
        return new Response(`JOBSIFT_SEALED_REVIEW=${requestId}:1/1:${envelope}`);
      }
      throw new Error("Unexpected GitHub path");
    },
  };
}

test("signed owner request reads only its explicitly matched deferred profile; wrong ticket, expiry and default off fail closed", async () => {
  const fake = fakeGitHub();
  const previous = { ...process.env };
  const fetch = globalThis.fetch;
  const ownerSecret = Buffer.alloc(32, 42);
  Object.assign(process.env, {
    JOBSIFT_OPERATOR_CAPABILITY_SECRET: capKey,
    JOBSIFT_GITHUB_TOKEN: githubToken,
    JOBSIFT_PROVISIONING_KEY: key.toString("base64url"),
    JOBSIFT_REQUIRE_OWNER_AUTH: "1",
    JOBSIFT_OWNER_SESSION_SECRET: ownerSecret.toString("base64url"),
    JOBSIFT_OWNER_ACCESS_KEY_SHA256: "0".repeat(64),
    JOBSIFT_DEFERRED_REVIEW_READ_ENABLED: "1",
  });
  globalThis.fetch = fake.fetch;
  const cookie = OWNER_COOKIE + "=" + issueOwnerSession(ownerSecret);
  const url = domain + "/api/control/review";
  const start = (body: Record<string, unknown>, auth = true, origin = domain) => POST(new NextRequest(url, {
    method: "POST", headers: {
      "content-type": "application/json", host: "127.0.0.1:3000", origin, ...(auth ? { cookie } : {}),
    }, body: JSON.stringify({
      evidence_kind: "deferred", profile_id: profile, profile_capability: issueOperatorCapability(capKey, profile),
      ...body,
    }),
  }));
  try {
    expect((await start({}, false)).status).toBe(401);
    expect((await start({}, true, "https://external.invalid")).status).toBe(403);
    const normalized = new NextRequest("http://localhost:3000/api/control/review", {
      method: "POST", headers: { "content-type": "application/json", host: "127.0.0.1:3000", origin: domain, cookie },
      body: JSON.stringify({ profile_id: profile, evidence_kind: "batch" }),
    });
    expect((await POST(normalized)).status).toBe(403);
    expect((await start({ profile_id: other })).status).toBe(403);
    expect((await start({ batch_id: "never-a-batch" })).status).toBe(400);
    expect(fake.reads).toBe(0);
    const opened = await start({});
    expect(opened.status).toBe(202);
    const ticket = (await opened.json()).data.deferred_ticket;
    const lookup = (signed = ticket, kind = "deferred", oid = cookie) => GET(new NextRequest(
      `${url}?evidence_kind=${kind}&control_request_id=${fake.requestId}`,
      { headers: { "x-jobsift-deferred-ticket": signed ?? "", cookie: oid } },
    ));
    expect((await lookup("", "deferred", "")).status).toBe(401);
    expect((await lookup("wrong-ticket")).status).toBe(403);
    expect((await lookup(ticket, "batch")).status).toBe(502);
    const ready = await lookup();
    expect(ready.status).toBe(200);
    expect(ready.headers.get("cache-control")).toBe("no-store");
    const body = await ready.json();
    expect(body.data.deferred.items.map((item: { application_link: string }) => item.application_link))
      .toEqual([applicantLink, workableLink]);
    for (const invalid of [
      workableLink.replace("flosum", "foreign"),
      workableLink + "/apply",
      workableLink + "?ref=fixture",
    ]) {
      fake.workableUrl = invalid;
      expect((await lookup()).status).toBe(502);
    }
    fake.workableUrl = workableLink;
    fake.gemUrl = gemLink;
    const withGem = await lookup();
    expect(withGem.status).toBe(200);
    expect((await withGem.json()).data.deferred.items.map((item: { application_link: string }) => item.application_link))
      .toEqual([applicantLink, workableLink, gemLink]);
    for (const invalid of [
      gemLink.replace("jobs.gem.com", "jobs.gem.com.external.invalid"),
      gemLink + "?ref=fixture", gemLink + "/apply", " " + gemLink, gemLink + "/",
      "https://jobs.gem.com/gem-fixture/" + "a".repeat(200) + " suffix",
    ]) {
      fake.gemUrl = invalid;
      expect((await lookup()).status).toBe(502);
    }
    fake.gemUrl = null;
    fake.pinpointUrl = pinpointLink;
    const withPinpoint = await lookup();
    expect(withPinpoint.status).toBe(200);
    expect((await withPinpoint.json()).data.deferred.items.map((item: { application_link: string }) => item.application_link))
      .toEqual([applicantLink, workableLink, pinpointLink]);
    for (const invalid of [
      pinpointLink.replace(".pinpointhq.com", ".pinpointhq.com.external.invalid"),
      pinpointLink + "?ref=fixture", pinpointLink + "/applications/new", " " + pinpointLink,
      pinpointLink + "/", pinpointLink.replace("01234567-", "012345678"),
    ]) {
      fake.pinpointUrl = invalid;
      expect((await lookup()).status).toBe(502);
    }
    fake.pinpointUrl = null;
    fake.teamtailorUrl = teamtailorLink;
    const withTeamtailor = await lookup();
    expect(withTeamtailor.status).toBe(200);
    expect((await withTeamtailor.json()).data.deferred.items.map((item: { application_link: string }) => item.application_link))
      .toEqual([applicantLink, workableLink, teamtailorLink]);
    for (const invalid of [
      teamtailorLink.replace(".teamtailor.com", ".teamtailor.com.external.invalid"),
      teamtailorLink + "?ref=fixture", teamtailorLink + "/applications/new", " " + teamtailorLink,
      teamtailorLink + "/", teamtailorLink.replace("123456-", "0-"), teamtailorLink.replace("123456-", "001-"),
    ]) {
      fake.teamtailorUrl = invalid;
      expect((await lookup()).status).toBe(502);
    }
    fake.teamtailorUrl = null;
    fake.breezyUrl = breezyLink;
    const withBreezy = await lookup();
    expect(withBreezy.status).toBe(200);
    expect((await withBreezy.json()).data.deferred.items.map((item: { application_link: string }) => item.application_link))
      .toEqual([applicantLink, workableLink, breezyLink]);
    for (const invalid of [
      breezyLink.replace(".breezy.hr", ".breezy.hr.external.invalid"),
      breezyLink + "?ref=fixture", breezyLink + "/apply", " " + breezyLink,
      breezyLink + "/", breezyLink.replace("0a68003e12a0", "0a68003e1"),
      breezyLink.replace("0a68003e12a0", "0A68003E12A0"),
    ]) {
      fake.breezyUrl = invalid;
      expect((await lookup()).status).toBe(502);
    }
    fake.breezyUrl = null;
    for (const valid of [personioLink, personioLink.replace("language=en", "language=de"), personioLink.split("?")[0]]) {
      fake.personioUrl = valid;
      const withPersonio = await lookup();
      expect(withPersonio.status).toBe(200);
      expect((await withPersonio.json()).data.deferred.items.map((item: { application_link: string }) => item.application_link))
        .toEqual([applicantLink, workableLink, valid]);
    }
    for (const invalid of [
      personioLink.replace(".de/", ".de.external.invalid/"), personioLink + "&ref=fixture",
      personioLink.replace("language=en", "language=fr"),
      personioLink.replace("?language", "/apply?language"), " " + personioLink,
      personioLink.replace("1234567", "01234567"), personioLink.replace("https://", "https://a@"),
    ]) {
      fake.personioUrl = invalid;
      expect((await lookup()).status).toBe(502);
    }
    fake.personioUrl = null;
    expect(body.data.deferred.items[0].release_ready).toBeUndefined();
    expect(body.data.deferred.items[0].posted_at).toBeUndefined();
    fake.profile = other;
    const outOfScope = await lookup();
    expect(outOfScope.status).toBe(502);
    expect(await outOfScope.text()).not.toContain(applicantLink);
    fake.profile = profile;
    fake.expired = true;
    expect((await (await lookup()).json()).data.deferred.items).toEqual([]);
    delete process.env.JOBSIFT_DEFERRED_REVIEW_READ_ENABLED;
    expect((await start({})).status).toBe(503);
    expect((await lookup()).status).toBe(503);
  } finally {
    globalThis.fetch = fetch;
    for (const name of Object.keys(process.env)) if (!(name in previous)) delete process.env[name];
    Object.assign(process.env, previous);
  }
});

test("actual signed Review page shows unverified links in an isolated panel, without a release action", async ({ page }) => {
  const accessKey = process.env.JOBSIFT_OWNER_TEST_KEY;
  test.skip(!accessKey || process.env.JOBSIFT_DEFERRED_REVIEW_READ_ENABLED !== "1", "needs isolated signed browser configuration");
  const cap = issueOperatorCapability(capKey, profile);
  await page.route("**/api/control/status**", async (route) => route.fulfill({ json: { data: {
    control_ready: true, inventory: { state: "disabled" },
    operator_snapshot: { complete: true, truncated: false, profiles: [{
      profile_id: profile, operator_managed: true, profile_status: "active",
      client_name: "Fixture Client", destination_name: "Fixture destination", control_capability: cap,
      delivery_mode: "review", batch_id: null,
    }] },
  } } }));
  const fake = fakeGitHub();
  let reviewRequests = 0;
  await page.route("**/api/control/review**", async (route) => {
    reviewRequests++;
    // Exercise the actual server handler with a disposable mock for its GitHub transport.
    const external = globalThis.fetch;
    const oldCap = process.env.JOBSIFT_OPERATOR_CAPABILITY_SECRET;
    process.env.JOBSIFT_OPERATOR_CAPABILITY_SECRET = capKey;
    const oldToken = process.env.JOBSIFT_GITHUB_TOKEN;
    const oldKey = process.env.JOBSIFT_PROVISIONING_KEY;
    globalThis.fetch = fake.fetch;
    process.env.JOBSIFT_GITHUB_TOKEN = githubToken;
    process.env.JOBSIFT_PROVISIONING_KEY = key.toString("base64url");
    try {
      const req = route.request();
      const headers = await req.allHeaders();
      headers.host ??= new URL(req.url()).host;
      const request = new NextRequest(req.url(), {
        method: req.method(), headers, body: req.postData() ?? undefined,
      });
      const response = req.method() === "POST" ? await POST(request) : await GET(request);
      await route.fulfill({ status: response.status, body: await response.text(), contentType: "application/json" });
    } finally {
      globalThis.fetch = external;
      if (oldCap === undefined) delete process.env.JOBSIFT_OPERATOR_CAPABILITY_SECRET;
      else process.env.JOBSIFT_OPERATOR_CAPABILITY_SECRET = oldCap;
      if (oldToken === undefined) delete process.env.JOBSIFT_GITHUB_TOKEN;
      else process.env.JOBSIFT_GITHUB_TOKEN = oldToken;
      if (oldKey === undefined) delete process.env.JOBSIFT_PROVISIONING_KEY;
      else process.env.JOBSIFT_PROVISIONING_KEY = oldKey;
    }
  });
  await page.setViewportSize({ width: 360, height: 800 });
  await page.goto("/review");
  await expect(page).toHaveURL(/owner-login/);
  await page.getByLabel("Owner access key").fill(accessKey!);
  await page.getByRole("button", { name: "Unlock JobSift" }).click();
  await page.goto("/review");
  const panel = page.getByRole("region", { name: "Unverified candidates" });
  await expect(panel).toBeVisible();
  expect(reviewRequests).toBe(0);
  await panel.getByRole("button", { name: "Load unverified jobs" }).click();
  await expect(panel.getByText("Fixture Software Engineer")).toBeVisible();
  await expect(panel.getByText("Workable Software Engineer")).toBeVisible();
  const links = panel.getByRole("link", { name: "Open employer posting" });
  await expect(links.nth(0)).toHaveAttribute("href", applicantLink);
  await expect(links.nth(1)).toHaveAttribute("href", workableLink);
  await expect(panel.getByRole("button", { name: /send|release/i })).toHaveCount(0);
  fake.expired = true;
  await panel.getByRole("button", { name: "Refresh unverified jobs" }).click();
  await expect(panel.getByText("No current unverified candidates for this client.")).toBeVisible();
});
