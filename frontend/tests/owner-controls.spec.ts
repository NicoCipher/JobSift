import { expect, test } from "@playwright/test";
import { NextRequest } from "next/server";
import { randomBytes } from "node:crypto";
import { POST as logout } from "../app/api/owner/logout/route";
import { POST as login } from "../app/api/owner/session/route";
import { POST as dispatch } from "../app/api/control/dispatch/route";
import { POST as review } from "../app/api/control/review/route";
import { POST as onboard } from "../app/api/onboarding/route";
import { createLoginLimit } from "../lib/login-limit";
import { issueOwnerSession, OWNER_COOKIE } from "../lib/owner-auth";
import { operatorCapabilityKey, issueOperatorCapability, verifyOperatorCapability } from "../lib/operator-capability";

const origin = "https://jobsift.example";
const secret = randomBytes(32);
const before = { ...process.env };
test.beforeEach(() => {
  Object.assign(process.env, {
    JOBSIFT_REQUIRE_OWNER_AUTH: "1",
    JOBSIFT_OWNER_SESSION_SECRET: secret.toString("base64url"),
    JOBSIFT_OWNER_ACCESS_KEY_SHA256: "0".repeat(64),
  });
});
test.afterEach(() => { process.env = { ...before }; });

function request(source?: string) {
  return new NextRequest(origin, { method: "POST", headers: {
    host: "jobsift.example", ...(source ? { origin: source } : {}),
    cookie: OWNER_COOKIE + "=" + issueOwnerSession(secret),
  }, body: new URLSearchParams({ access_key: "private-invalid-input" }) });
}

test("owner mutations require a matching origin even with a valid session", async () => {
  for (const handler of [logout, login, dispatch, review, onboard]) {
    for (const source of [undefined, "https://other.example"]) {
      expect((await handler(request(source))).status).toBe(403);
    }
  }
  const response = await logout(request(origin));
  expect(response.status).toBe(303);
  expect(response.headers.get("location")).toBe(origin + "/owner-login");
  expect(response.cookies.get(OWNER_COOKIE)).toMatchObject({ value: "", path: "/", maxAge: 0, secure: true });
});

test("profile signing requires independent secret and rejects legacy signatures", () => {
  const token = randomBytes(32).toString("base64url");
  process.env.JOBSIFT_GITHUB_TOKEN = token;
  for (const value of ["", "invalid", token, secret.toString("base64url")]) {
    process.env.JOBSIFT_OPERATOR_CAPABILITY_SECRET = value;
    expect(operatorCapabilityKey()).toBe("");
  }
  const profile = "1234567890abcdef";
  const key = randomBytes(32).toString("base64url");
  process.env.JOBSIFT_OPERATOR_CAPABILITY_SECRET = key;
  expect(operatorCapabilityKey()).toBe(key);
  expect(verifyOperatorCapability(operatorCapabilityKey(), profile, issueOperatorCapability(token, profile)!)).toBe(false);
  expect(verifyOperatorCapability(operatorCapabilityKey(), profile, issueOperatorCapability(key, profile)!)).toBe(true);
});

test("owner login limits bursts, reports failures without input and resets after one minute", async () => {
  const limit = createLoginLimit();
  for (let i = 0; i < 10; i++) expect(limit(0)).toBe(0);
  expect(limit(59_999)).toBe(1);
  expect(limit(60_000)).toBe(0);
  const logs: string[] = [];
  const warn = console.warn;
  console.warn = (...args) => logs.push(args.join(" "));
  try {
    // Other route tests can share this worker's window. Check the exact
    // threshold above with a fresh counter and exercise HTTP behavior here.
    let response = await login(request(origin));
    for (let i = 0; i < 10 && response.status !== 429; i++) {
      expect(response.status).toBe(303);
      response = await login(request(origin));
    }
    expect(response.status).toBe(429);
    expect(Number(response.headers.get("retry-after"))).toBeGreaterThan(0);
    expect(logs.join(" ")).toContain("invalid_key");
    expect(logs.join(" ")).toContain("rate_limit");
    expect(logs.join(" ")).not.toContain("private-invalid-input");
  } finally {
    console.warn = warn;
  }
});
