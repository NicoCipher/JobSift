import { createHash, randomBytes } from "node:crypto";
import { expect, test } from "@playwright/test";
import { NextRequest } from "next/server";
import { OWNER_COOKIE, issueOwnerSession, validOwnerLoginOrigin, verifyOwnerSession } from "../lib/owner-auth";
import { POST as ownerLogin } from "../app/api/owner/session/route";

test("owner session signatures cannot be forged or used after expiration", () => {
  const secret = randomBytes(32);
  const issuedAt = 1791500000000;
  const session = issueOwnerSession(secret, issuedAt);
  expect(verifyOwnerSession(session, secret, issuedAt + 1000)).toBe(true);
  expect(verifyOwnerSession(session, randomBytes(32), issuedAt + 1000)).toBe(false);
  expect(verifyOwnerSession(session, secret, issuedAt + 24 * 60 * 60 * 1000 + 1)).toBe(false);
  expect(verifyOwnerSession(session.slice(0, -1) + (session.endsWith("A") ? "B" : "A"), secret, issuedAt + 1000)).toBe(false);
});

test("owner-only API rejects unauthenticated commands and accepts a signed session", async ({ request }) => {
  const key = process.env.JOBSIFT_OWNER_TEST_KEY;
  test.skip(process.env.JOBSIFT_REQUIRE_OWNER_AUTH !== "1" || !key,
    "Run this integration test with isolated owner authentication configured.");
  if (!key) throw new Error("This test requires isolated owner credentials.");
  expect(createHash("sha256").update(key).digest("hex")).toBe(process.env.JOBSIFT_OWNER_ACCESS_KEY_SHA256);
  expect((await request.get("/operations")).status()).toBe(404);
  expect((await request.get("/owner-login")).status()).toBe(404);
  expect((await request.get("/api/control/status")).status()).toBe(401);
  const origin = "http://127.0.0.1:3000";
  const session = await request.post("/api/owner/session", {
    headers: { Origin: origin },
    form: { access_key: key },
  });
  expect(session.status()).toBe(200);
  expect(await session.json()).toEqual({ authenticated: true });
  const response = await request.post("/api/control/dispatch", {
    data: { command: "invalid-command" },
  });
  // Reach existing input validation without contacting GitHub.
  expect(response.status()).toBe(400);
  expect((await request.post("/api/control/dispatch", {
    headers: { Origin: "https://example.invalid" },
    data: { command: "invalid-command" },
  })).status()).toBe(403);
});

test("owner login checks real request Host and Origin without trusting a reconstructed URL", () => {
  const request = (host: string, origin?: string, site?: string) => new NextRequest(
    "http://localhost:3100/api/owner/session",
    { method: "POST", headers: {
      host,
      ...(origin ? { origin } : {}),
      ...(site ? { "sec-fetch-site": site } : {}),
    } },
  );

  // CI starts Next on 127.0.0.1 even when NextRequest uses localhost internally.
  expect(validOwnerLoginOrigin(request("127.0.0.1:3100", "http://127.0.0.1:3100", "same-origin"))).toBe(true);
  expect(validOwnerLoginOrigin(request("jobsift.example", "https://jobsift.example", "same-origin"))).toBe(true);
  expect(validOwnerLoginOrigin(request("127.0.0.1:3100", "https://evil.example", "cross-site"))).toBe(false);
  expect(validOwnerLoginOrigin(request("127.0.0.1:3100", "http://localhost:3100"))).toBe(false);
  expect(validOwnerLoginOrigin(request("jobsift.example", "http://jobsift.example"))).toBe(false);
  expect(validOwnerLoginOrigin(request("jobsift.example"))).toBe(false);
});

test("owner session returns JSON and uses the validated cookie security", async () => {
  const key = randomBytes(32).toString("base64url");
  const oldDigest = process.env.JOBSIFT_OWNER_ACCESS_KEY_SHA256;
  const oldSecret = process.env.JOBSIFT_OWNER_SESSION_SECRET;
  process.env.JOBSIFT_OWNER_ACCESS_KEY_SHA256 = createHash("sha256").update(key).digest("hex");
  process.env.JOBSIFT_OWNER_SESSION_SECRET = randomBytes(32).toString("base64url");

  const signIn = (origin: string, host: string, accessKey: string) =>
    ownerLogin(new NextRequest("http://localhost:3100/api/owner/session", {
      method: "POST",
      headers: {
        host,
        origin,
        "sec-fetch-site": "same-origin",
        "content-type": "application/x-www-form-urlencoded",
      },
      body: new URLSearchParams({ access_key: accessKey }).toString(),
    }));

  try {
    // NextRequest's internal URL can be localhost even for a 127.0.0.1 browser.
    const allowed = await signIn("http://127.0.0.1:3100", "127.0.0.1:3100", key);
    expect(allowed.status).toBe(200);
    expect(await allowed.json()).toEqual({ authenticated: true });
    expect(allowed.headers.get("location")).toBeNull();
    expect(allowed.cookies.get(OWNER_COOKIE)?.value).toBeTruthy();
    expect(allowed.cookies.get(OWNER_COOKIE)?.secure).toBe(false);

    const denied = await signIn("http://127.0.0.1:3100", "127.0.0.1:3100", "wrong-key");
    expect(denied.status).toBe(401);
    expect(denied.headers.get("location")).toBeNull();
    expect(denied.cookies.get(OWNER_COOKIE)).toBeUndefined();

    // A validated HTTPS origin must also produce a Secure session cookie.
    const https = await signIn("https://jobsift.example", "jobsift.example", key);
    expect(https.status).toBe(200);
    expect(https.headers.get("location")).toBeNull();
    expect(https.cookies.get(OWNER_COOKIE)?.secure).toBe(true);
  } finally {
    if (oldDigest === undefined) delete process.env.JOBSIFT_OWNER_ACCESS_KEY_SHA256;
    else process.env.JOBSIFT_OWNER_ACCESS_KEY_SHA256 = oldDigest;
    if (oldSecret === undefined) delete process.env.JOBSIFT_OWNER_SESSION_SECRET;
    else process.env.JOBSIFT_OWNER_SESSION_SECRET = oldSecret;
  }
});
