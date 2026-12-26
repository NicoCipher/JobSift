import { expect, test } from "@playwright/test";
import { NextRequest } from "next/server";
import { POST } from "../app/api/onboarding/route";
import { onboardingCountryCodes } from "../lib/onboarding-countries";

test("country picker preserves full codes and accepts several explicit countries", () => {
  expect(onboardingCountryCodes("pl, de,PL".split(","))).toEqual(["PL", "DE"]);
  expect(onboardingCountryCodes("Poland, DE".split(","))).toBeNull();
  expect(onboardingCountryCodes("PL, ".split(","))).toBeNull();
  expect(onboardingCountryCodes(Array(65).fill("PL"))).toBeNull();
});

test("onboarding route accepts both country shapes without truncation or broadening", async () => {
  const savedFetch = globalThis.fetch;
  const savedToken = process.env.JOBSIFT_GITHUB_TOKEN;
  const savedKey = process.env.JOBSIFT_PROVISIONING_KEY;
  const calls: string[] = [];
  process.env.JOBSIFT_GITHUB_TOKEN = "offline-fixture-token";
  process.env.JOBSIFT_PROVISIONING_KEY = Buffer.alloc(32, 7).toString("base64url");
  globalThis.fetch = async (url) => {
    calls.push(String(url));
    return Response.json({}, { status: 403 });
  };

  async function launch(scope: Record<string, unknown>) {
    return POST(new NextRequest("http://localhost:3000/api/onboarding", {
      method: "POST",
      headers: { host: "localhost:3000", "content-type": "application/json", origin: "http://localhost:3000" },
      body: JSON.stringify({
        operation: "create_client",
        payload: {
          client_name: "Fixture",
          criteria: {
            role_titles: ["Software Engineer"], work_modes: ["remote"],
            freshness_hours: 72, ...scope,
          },
          daily_limit: 250, delivery_mode: "review", timezone: "Africa/Lagos",
          sheet: { url: "https://docs.google.com/spreadsheets/d/fake-sheet/edit", tab: "Jobs" },
        },
      }),
    }));
  }

  try {
    for (const scope of [
      {}, { country: "USextra" }, { countries: ["PL", "Germany"] },
      { countries: [] }, { country: "US", countries: ["PL"] },
    ]) {
      const result = await launch(scope);
      expect(result.status).toBe(400);
    }
    expect(calls).toEqual([]);

    for (const scope of [{ country: " us " }, { countries: [" pl ", "DE"] }]) {
      const result = await launch(scope);
      // Accepted by input checks, then held before any credentials or dispatch.
      expect(result.status).toBe(503);
      const body = await result.json();
      expect(body.error.code).toBe("PROVISIONING_ADMISSION_HELD");
      expect(body.error.stage).toBe("admission");
    }
    expect(calls).toEqual([]);
  } finally {
    globalThis.fetch = savedFetch;
    if (savedToken === undefined) delete process.env.JOBSIFT_GITHUB_TOKEN;
    else process.env.JOBSIFT_GITHUB_TOKEN = savedToken;
    if (savedKey === undefined) delete process.env.JOBSIFT_PROVISIONING_KEY;
    else process.env.JOBSIFT_PROVISIONING_KEY = savedKey;
  }
});
