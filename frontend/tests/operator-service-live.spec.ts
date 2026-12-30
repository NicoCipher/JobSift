import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import { expect, test, type Response } from "@playwright/test";
import { OWNER_COOKIE, issueOwnerSession } from "../lib/owner-auth";

// Explicit opt-in. Provision a new synthetic directory with
// tests/fixtures/operator_service_browser_fixture.py, then start the normal
// loopback service with its private config and capture its local access log.
// Never run against an owner or live private catalogue.
test("signed mobile browser reads real disposable operator service through BFF", async ({ page, baseURL }) => {
  test.skip(process.env.JOBSIFT_TEST_REAL_SERVICE !== "1" || process.env.NEXT_PUBLIC_JOBSIFT_LIVE !== "1" ||
    process.env.JOBSIFT_REQUIRE_OWNER_AUTH !== "1",
    "Requires separately provisioned disposable loopback service and owner fixture.");
  test.setTimeout(120000);
  const db = process.env.JOBSIFT_SERVICE_TEST_DB!;
  const serviceLog = process.env.JOBSIFT_SERVICE_TEST_LOG!;
  const key = process.env.JOBSIFT_OWNER_TEST_KEY!;
  expect(db).toBeTruthy();
  expect(serviceLog).toBeTruthy();
  expect(key).toBeTruthy();
  expect(createHash("sha256").update(key).digest("hex")).toBe(process.env.JOBSIFT_OWNER_ACCESS_KEY_SHA256);
  const hash = () => createHash("sha256").update(readFileSync(db)).digest("hex");
  const originalHash = hash();
  const base = "/api/operator";
  const client = `${base}/clients/fixture-browser-client`;
  const ids: string[] = [];
  const external: string[] = [];
  const origin = new URL(baseURL!).origin;
  expect(new URL(origin).hostname).toBe("127.0.0.1");
  expect(process.env.JOBSIFT_SERVICE_URL).toMatch(/^http:\/\/127\.0\.0\.1:\d+$/);
  await page.context().route("**/*", route => {
    const url = new URL(route.request().url());
    if (url.origin === origin) return route.continue();
    external.push(url.origin);
    return route.abort();
  });
  await page.setViewportSize({ width: 360, height: 850 });
  const serviceReads = () => (readFileSync(serviceLog, "utf8").match(/GET \/api\/v1\//g) ?? []).length;
  const anonymousReads = serviceReads();
  expect(anonymousReads).toBe(0);
  const signingSecret = Buffer.from(process.env.JOBSIFT_OWNER_SESSION_SECRET!, "base64url");
  const issued = issueOwnerSession(signingSecret);
  const invalid = issued.slice(0, -1) + (issued.endsWith("A") ? "B" : "A");
  const expired = issueOwnerSession(signingSecret, Date.now() - 25 * 60 * 60 * 1000);
  for (const cookie of [undefined, invalid, expired]) {
    await page.context().clearCookies();
    if (cookie) await page.context().addCookies([{ name: OWNER_COOKIE, value: cookie, url: origin }]);
    const unauthorized = await page.request.get(`${base}/session`);
    expect(unauthorized.status()).toBe(401);
    expect((await unauthorized.json()).error.code).toBe("OWNER_AUTH_REQUIRED");
    await page.goto("/jobs");
    await expect(page).toHaveURL(/owner-login/);
    const html = await page.content();
    for (const marker of ["Disposable Client Marker", "Disposable Operator Marker", "fixture-browser-client",
      "fixture-operator", "fixture-destination"]) {
      expect(html.includes(marker), "private service metadata serialized before sign-in").toBe(false);
    }
    expect(serviceReads()).toBe(anonymousReads);
  }
  await page.context().clearCookies();
  await page.getByLabel("Owner access key").fill(key);
  await page.getByRole("button", { name: "Unlock JobSift" }).click();
  await expect(page).toHaveURL(/\/operations/);

  const inspectResponse = async (r: Response) => {
    expect(r.status()).toBe(200);
    const data = await r.json();
    expect(r.headers()["x-request-id"]).toBe(data.meta.request_id);
    expect(r.headers()["cache-control"]).toBe("no-store");
    ids.push(data.meta.request_id);
    return data;
  };
  const postings = (r: Response) => r.url().includes(`${client}/jobs?`) && r.status() === 200;
  const first = page.waitForResponse(postings);
  await page.goto("/jobs");
  const pageOne = await inspectResponse(await first);
  expect(pageOne.data).toHaveLength(40);
  expect(pageOne.page.known_total.value).toBe(42);
  expect(pageOne.meta.snapshot_id).toBe(pageOne.page.snapshot_id);
  await expect(page.getByText("Registered service evidence", { exact: false }).first()).toBeVisible();
  await expect(page.getByText("Hidden role marker")).toHaveCount(0);
  const second = page.waitForResponse(postings);
  await page.getByRole("button", { name: "Next", exact: true }).click();
  const pageTwo = await inspectResponse(await second);
  expect(pageTwo.data).toHaveLength(2);
  expect(pageTwo.page.snapshot_id).toBe(pageOne.page.snapshot_id);
  expect(new Set([...pageOne.data, ...pageTwo.data].map(row => row.posting_id)).size).toBe(42);
  const link = page.getByRole("link", { name: pageTwo.data[0].title, exact: true }).last();
  const href = await link.getAttribute("href");
  expect(href).toContain(`snapshot_id=${pageOne.page.snapshot_id}`);
  const detailPage = await page.context().newPage();
  await detailPage.setViewportSize({ width: 360, height: 850 });
  const detailWait = detailPage.waitForResponse(r => r.url().includes(`${client}/jobs/postings/`) && r.status() === 200);
  await detailPage.goto(href!);
  const detail = await inspectResponse(await detailWait);
  expect(detail.data.posting_id).toBe(pageTwo.data[0].posting_id);
  expect(detail.meta.snapshot_id).toBe(pageOne.page.snapshot_id);
  await expect(detailPage.getByRole("heading", { name: detail.data.title, exact: true })).toBeVisible();

  const read = async (path: string, expectedStatus = 200, method = "GET") => {
    const result = await detailPage.evaluate(async ({ path, method }) => {
      const response = await fetch(path, { method, cache: "no-store" });
      return { status: response.status, requestId: response.headers.get("x-request-id"),
        body: await response.json().catch(() => null) };
    }, { path, method });
    expect(result.status).toBe(expectedStatus);
    if (method === "GET") {
      expect(result.requestId).toBe(result.body.meta?.request_id ?? result.body.error?.request_id);
      expect(result.requestId).toBeTruthy();
      ids.push(result.requestId!);
    }
    return result.body;
  };
  const session = await read(`${base}/session`);
  expect(session.data.authentication_mode).toBe("trusted_development");
  expect(session.data.client_scopes.map((s: { client_id: string }) => s.client_id)).toEqual(["fixture-browser-client"]);
  const allowed = Object.entries(session.data.client_scopes[0].capabilities)
    .filter(([, v]) => (v as { allowed: boolean }).allowed).map(([k]) => k).sort();
  expect(allowed).toEqual(["can_read_briefs", "can_read_history", "can_read_jobs"]);
  expect((await read(client)).data.display_name).toBe("Disposable Client Marker");
  expect((await read(`${client}/history`)).data).toHaveLength(2);
  expect((await read(`${client}/briefs`)).data[0].brief_id).toBe("fixture-brief");
  expect((await read(`${client}/briefs/fixture-brief/revisions`)).data[0].brief_revision_id).toBe("fixture-revision");
  expect((await read(`${client}/briefs/fixture-revision`)).data.brief_revision_id).toBe("fixture-revision");
  expect((await read(`${base}/clients/fixture-hidden-client/jobs`, 404)).error.code).toBe("NOT_FOUND");
  expect((await read(`${client}/runs`, 404)).error.code).toBe("NOT_FOUND");
  expect((await read(`${client}/diagnostics`, 404)).error.code).toBe("NOT_FOUND");
  expect((await read(`${client}/jobs?snapshot_id=invalid&representation=postings`, 409)).error.code).toBe("SNAPSHOT_EXPIRED");
  await read(`${client}/jobs`, 405, "POST");
  expect(new Set(ids).size).toBe(ids.length);
  expect(hash()).toBe(originalHash);
  expect(external).toEqual([]);
  console.log(`Real loopback service: 42 synthetic posting rows, ${ids.length} correlated request IDs (first ${ids[0]}), zero unauthenticated service reads, readonly DB digest unchanged.`);
});

test("explicit trusted local service remains readable without optional owner gate", async ({ page, baseURL }) => {
  test.skip(process.env.JOBSIFT_TEST_REAL_SERVICE !== "1" || process.env.NEXT_PUBLIC_JOBSIFT_LIVE !== "1" ||
    process.env.JOBSIFT_REQUIRE_OWNER_AUTH === "1", "Requires disposable no-owner local-service mode.");
  const db = process.env.JOBSIFT_SERVICE_TEST_DB!;
  expect(db).toBeTruthy();
  const hash = () => createHash("sha256").update(readFileSync(db)).digest("hex");
  const before = hash();
  const origin = new URL(baseURL!).origin;
  expect(new URL(origin).hostname).toBe("127.0.0.1");
  expect(process.env.JOBSIFT_SERVICE_URL).toMatch(/^http:\/\/127\.0\.0\.1:\d+$/);
  await page.context().route("**/*", route => new URL(route.request().url()).origin === origin
    ? route.continue() : route.abort());
  const first = page.waitForResponse(r => r.url().includes("/api/operator/clients/fixture-browser-client/jobs?") && r.status() === 200);
  await page.goto("/jobs");
  const response = await first;
  const data = await response.json();
  expect(data.page.known_total.value).toBe(42);
  expect(response.headers()["x-request-id"]).toBe(data.meta.request_id);
  await expect(page.getByText("Registered service evidence", { exact: false }).first()).toBeVisible();
  expect(hash()).toBe(before);
});
