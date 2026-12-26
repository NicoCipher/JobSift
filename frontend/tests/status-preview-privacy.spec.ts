import { createCipheriv } from "node:crypto";
import { expect, test } from "@playwright/test";
import { NextRequest } from "next/server";
import { GET } from "../app/api/control/status/route";
import { issueOwnerSession, OWNER_COOKIE } from "../lib/owner-auth";
import { encryptProvisioningPayload } from "../lib/provisioning-crypto";

const key = Buffer.alloc(32, 20).toString("base64url");
const profileId = "0123456789abcdef";
const batchId = "01234567-89ab-5cde-8fab-0123456789ab";
const preview = [{
  ordinal: 1, title: "Owner preview", company: "Example employer",
  link: "https://example.net/current-private-shortlist", platform: "Test",
}];

function sealPreview(context: string) {
  const nonce = Buffer.alloc(12, 6);
  const cipher = createCipheriv("aes-256-gcm", Buffer.from(key, "base64url"), nonce);
  cipher.setAAD(Buffer.from(context));
  const body = Buffer.concat([cipher.update(JSON.stringify(preview)), cipher.final()]);
  return ["v1", ...[nonce, body, cipher.getAuthTag()].map((part) => part.toString("base64url"))].join(".");
}

test("owner status displays authenticated previews while ignoring public plaintext and preserving state", async () => {
  const originalFetch = globalThis.fetch;
  const names = ["JOBSIFT_GITHUB_TOKEN", "JOBSIFT_PROVISIONING_KEY", "JOBSIFT_REQUIRE_OWNER_AUTH",
    "JOBSIFT_OWNER_SESSION_SECRET", "JOBSIFT_OWNER_ACCESS_KEY_SHA256", "JOBSIFT_OPERATOR_CAPABILITY_SECRET"] as const;
  const previous = names.map((name) => process.env[name]);
  const ownerSecret = Buffer.alloc(32, 43);
  process.env.JOBSIFT_GITHUB_TOKEN = "fixture-github-token";
  process.env.JOBSIFT_PROVISIONING_KEY = key;
  process.env.JOBSIFT_REQUIRE_OWNER_AUTH = "1";
  process.env.JOBSIFT_OWNER_SESSION_SECRET = ownerSecret.toString("base64url");
  process.env.JOBSIFT_OWNER_ACCESS_KEY_SHA256 = "0".repeat(64);
  process.env.JOBSIFT_OPERATOR_CAPABILITY_SECRET = Buffer.alloc(32, 13).toString("base64url");

  const oldPrivateLink = "https://example.net/ignored-legacy-preview";
  const sheetUrl = "https://docs.google.com/spreadsheets/d/private-sheet-fixture/edit#gid=7";
  let sheetCiphertext = encryptProvisioningPayload(key, JSON.stringify({
    profile_id: profileId, sheet_url: sheetUrl, client_name: "Test client",
    destination_name: "Test Sheet",
  }));
  let publicClient: string | null = null;
  let publicDestination: string | null = null;
  let privateLabels = true;
  const expectedContext = `jobsift-operator-preview-v1:${profileId}:${batchId}`;
  let previewCiphertext: string | null = sealPreview(expectedContext);
  let runId = 9155;
  let requests = 0;
  globalThis.fetch = async (input) => {
    requests += 1;
    const url = String(input);
    if (url.includes("/runs?per_page=8")) {
      return Response.json({ workflow_runs: url.includes("/refresh-live-inventory.yml/") ? [{
        id: runId, run_number: runId, event: "workflow_dispatch", status: "completed",
        conclusion: "success", created_at: "2026-12-23T10:00:00Z", updated_at: "2026-12-23T10:01:00Z",
      }] : [] });
    }
    if (url.includes("/actions/workflows/")) return Response.json({ name: "Fixture", state: "active" });
    if (url.includes(`/actions/runs/${runId}/jobs?`)) {
      return Response.json({ jobs: [{ id: runId, name: "operator-snapshot", status: "completed" }] });
    }
    if (url.endsWith(`/actions/jobs/${runId}/logs`)) {
      return new Response("JOBSIFT_OPERATOR_STATE=" + JSON.stringify({
        schema_version: "operator-state-v1", observed_at: "2026-12-23T10:01:00Z", truncated: false,
        profiles: [{
          profile_id: profileId, profile_status: "paused", operator_managed: true, private_labels: privateLabels,
          client_name: publicClient, destination_name: publicDestination, sheet_ciphertext: sheetCiphertext,
          pending_batch: {
            batch_id: batchId, status: "prepared", selected_count: 1, requested_quota: 10,
            shortfall: 9, recovery_required: false, counts: { match_eligible_postings: 5 },
            preview: [{ ordinal: 1, title: "Ignored plaintext", link: oldPrivateLink }],
            preview_ciphertext: previewCiphertext,
          },
        }],
      }));
    }
    throw new Error("Unexpected GitHub route");
  };

  const route = "http://localhost:3000/api/control/status";
  const signed = new NextRequest(route, { headers: {
    cookie: OWNER_COOKIE + "=" + issueOwnerSession(ownerSecret),
  } });
  try {
    expect((await GET(new NextRequest(route))).status).toBe(401);
    expect(requests).toBe(0);
    const cases = [
      { form: sealPreview(expectedContext), expected: preview },
      { form: null, expected: [] },
      { form: sealPreview(expectedContext + "invalid"), expected: [] },
    ];
    for (const { form, expected } of cases) {
      runId += 1;
      previewCiphertext = form;
      const response = await GET(signed);
      expect(response.status).toBe(200);
      const text = await response.text();
      const state = JSON.parse(text).data.operator_snapshot;
      expect(state.complete).toBe(true);
      const profile = state.profiles[0];
      expect(profile).toMatchObject({
        profile_id: profileId, profile_status: "paused", batch_id: batchId,
        selected_count: 1, shortfall: 9, match_eligible_postings: 5,
      });
      expect(profile.pending_items).toEqual(expected);
      expect(profile.sheet_handle).toBeTruthy();
      expect(profile.control_capability).toBeTruthy();
      expect(profile.client_name).toBe("Test client");
      expect(profile.destination_name).toBe("Test Sheet");
      expect(text).not.toContain(oldPrivateLink);
      expect(text).not.toContain("Ignored plaintext");
      expect(text).not.toContain(sheetUrl);
      expect(text).not.toContain("preview_ciphertext");
    }
    // The same registered paused profile must not become a fictitious empty
    // client list or receive controls if its private labels cannot be opened.
    publicClient = "Untrusted public label";
    publicDestination = "Untrusted public destination";
    for (const invalid of [
      null,
      encryptProvisioningPayload(key, JSON.stringify({ profile_id: "ffffffffffffffff", sheet_url: sheetUrl,
        client_name: "Wrong scope", destination_name: "Wrong Sheet" })),
      encryptProvisioningPayload(key, JSON.stringify({ profile_id: profileId, sheet_url: sheetUrl,
        client_name: "Incomplete" })),
    ]) {
      runId += 1;
      sheetCiphertext = invalid;
      const response = await GET(signed);
      expect(response.status).toBe(200);
      const state = JSON.parse(await response.text()).data.operator_snapshot;
      expect(state.complete).toBe(false);
      expect(state.profiles[0]).toMatchObject({
        profile_id: profileId, profile_status: "paused", client_name: null, destination_name: null,
        sheet_handle: null, control_capability: null,
      });
    }
    // Legacy successful public labels remain compatible with old envelopes.
    runId += 1;
    privateLabels = false;
    publicClient = "Legacy client";
    publicDestination = "Legacy Sheet";
    sheetCiphertext = encryptProvisioningPayload(key, JSON.stringify({ profile_id: profileId, sheet_url: sheetUrl }));
    const legacyResponse = await GET(signed);
    const legacyState = JSON.parse(await legacyResponse.text()).data.operator_snapshot;
    expect(legacyState.complete).toBe(true);
    expect(legacyState.profiles[0]).toMatchObject({
      profile_id: profileId, profile_status: "paused", client_name: "Legacy client", destination_name: "Legacy Sheet",
    });
    expect(legacyState.profiles[0].control_capability).toBeTruthy();
  } finally {
    globalThis.fetch = originalFetch;
    names.forEach((name, index) => {
      if (previous[index] === undefined) delete process.env[name];
      else process.env[name] = previous[index];
    });
  }
});
