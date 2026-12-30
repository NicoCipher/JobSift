import assert from "node:assert/strict";
import { createCipheriv } from "node:crypto";
import { registerHooks } from "node:module";
import test from "node:test";

registerHooks({ resolve(specifier, context, nextResolve) {
  if (["./provisioning-crypto", "./canonical-profile-display", "./targeted-paused-registration-server", "./targeted-paused-registration-receipt"].includes(specifier)) return nextResolve(specifier + ".ts", context);
  return nextResolve(specifier, context);
}});
const { readCanonicalProfileDisplay } = await import("../../lib/canonical-profile-display.ts");
const key = Buffer.alloc(32, 4);
const expected = { runId: "123", headSha: "a".repeat(40), profileId: "b".repeat(16),
  clientName: "Synthetic client", destinationName: "Synthetic destination", pinSha256: "c".repeat(64) };
const run = { id: expected.runId, headSha: expected.headSha, attempt: 1,
  workflow: ".github/workflows/client-delivery-control.yml", event: "workflow_dispatch",
  conclusion: "success", headBranch: "diagnostic/canonical-profile-once-dec27", repositoryId: "1356268330", actorId: "155632225" };
const fixture = { schema_version: "operator-state-v1", display_only: true, catalogue_complete: false,
  controls_available: false, database: "jobsift", role: "neondb_owner", workflow: run.workflow,
  run_id: expected.runId, run_attempt: 1, head_sha: expected.headSha, pin_sha256: expected.pinSha256, observed_at: "2026-12-27T00:00:00Z",
  truncated: true, profiles: [{ profile_id: expected.profileId, client_name: expected.clientName,
    destination_name: expected.destinationName, profile_status: "active", delivery_mode: "review",
    daily_quota: 1, sheet_status: "ready", operator_managed: false, delivered_today: null, pending_batch: null }] };
function encode(payload) {
  const iv = Buffer.alloc(12, 3);
  const cipher = createCipheriv("aes-256-gcm", key, iv);
  cipher.setAAD(Buffer.from(`jobsift-canonical-profile-display-v1:${run.id}:1:${run.headSha}:${expected.profileId}`));
  const ciphertext = Buffer.concat([cipher.update(JSON.stringify(payload)), cipher.final()]);
  return "JOBSIFT_CANONICAL_PROFILE_DISPLAY_CIPHERTEXT=v1." +
    [iv, ciphertext, cipher.getAuthTag()].map(item => item.toString("base64url")).join(".");
}
const read = (log, metadata=run) => readCanonicalProfileDisplay(log, key.toString("base64url"), expected, metadata);
test("one historical configuration with no authority", () => {
  const log = encode(fixture);
  assert.ok(!log.includes(expected.clientName));
  const result = read(log);
  assert.equal(result.profile.profile_status, "active");
  assert.equal(result.catalogue_complete, false);
  assert.equal(result.controls_available, false);
  assert.equal(Object.hasOwn(result.profile, "control_capability"), false);
  assert.equal(Object.hasOwn(result.profile, "sheet_handle"), false);
});
test("foreign diagnostic, missing provenance, wrong run and replay hold", () => {
  const log = encode(fixture);
  for (const metadata of [{ ...run, headBranch: "diagnostic" }, { ...run, attempt: 2 },
    { ...run, actorId: "" }, { ...run, headSha: "c".repeat(40) }, { ...run, repositoryId: "1" }]) {
    assert.equal(read(log, metadata), null);
  }
  assert.equal(read(log + "\n" + log), null);
  assert.equal(read(log.replace("CIPHERTEXT=", "STATE=")), null);
});
test("managed receipt labels must be pinned from actual private output, not legacy aliases", () => {
  const actual = { clientName: "Actual synthetic managed", destinationName: "Actual synthetic destination" };
  const log = encode({ ...fixture, profiles: [{ ...fixture.profiles[0],
    client_name: actual.clientName, destination_name: actual.destinationName, operator_managed: true }] });
  assert.equal(read(log), null);
  const result = readCanonicalProfileDisplay(log, key.toString("base64url"), { ...expected, ...actual }, run);
  assert.equal(result.profile.client_name, actual.clientName);
  assert.equal(result.profile.destination_name, actual.destinationName);
  assert.equal(result.controls_available, false);
});
test("wrong DB, broad or control-bearing payload rejected", () => {
  for (const payload of [{ ...fixture, database: "neondb" },
    { ...fixture, profiles: [...fixture.profiles, ...fixture.profiles] },
    { ...fixture, controls_available: true }, { ...fixture, catalogue_complete: true },
    { ...fixture, display_only: false }, { ...fixture, truncated: false },
    { ...fixture, profiles: [{ ...fixture.profiles[0], control_capability: "synthetic" }] }]) {
    assert.equal(read(encode(payload)), null);
  }
});

const { readPinnedCanonicalProfile } = await import("../../lib/canonical-profile-display-server.ts");
const actor = { id: 155632225, login: "nicocipher" };
const repository = { id: 1356268330, full_name: "NicoCipher/JobSift", owner: actor };
const job = (id, name, conclusion) => ({ id, name, conclusion, status: "completed", run_id: 123,
  run_attempt: 1, head_sha: expected.headSha, steps: [{ name: "Read one canonical profile", status: "completed", conclusion: "success" }] });
test("exact protected one-shot metadata and no token forwarded to log storage", async () => {
  const calls = [];
  const fetcher = async (url, init) => {
    calls.push({ url, init });
    if (url.endsWith("/actions/runs/123")) return Response.json({
      id: 123, run_attempt: 1, head_sha: expected.headSha, head_branch: run.headBranch,
      path: run.workflow, event: "workflow_dispatch", status: "completed", conclusion: "success",
      repository, head_repository: repository, actor, triggering_actor: actor,
    });
    if (url.endsWith("/attempts/1/jobs?per_page=100")) return Response.json({
      total_count: 3, jobs: [job(1,"canonical-display-once","success"),job(2,"control","skipped"),job(3,"canonical-display-held","skipped")],
    });
    if (url.endsWith("/actions/jobs/1/logs")) return new Response(null, { status: 302,
      headers: { location: "https://synthetic.blob.core.windows.net/fixture" } });
    if (url === "https://synthetic.blob.core.windows.net/fixture") return new Response(encode(fixture));
    throw Error("unexpected");
  };
  const result = await readPinnedCanonicalProfile({ rawPin: JSON.stringify(expected),
    githubToken: "synthetic-private-token", provisioningKey: key.toString("base64url"), fetcher });
  assert.equal(result.controls_available, false);
  assert.equal(calls.length, 4);
  assert.equal(calls[3].init.headers.Authorization, undefined);
  assert.equal(calls[3].init.credentials, "omit");
  assert.ok(calls.slice(0, 3).every(call => call.init.method === "GET"));
  const before = calls.length;
  assert.equal(await readPinnedCanonicalProfile({ rawPin: "invalid", githubToken: "synthetic", provisioningKey: key.toString("base64url"), fetcher }), null);
  assert.equal(calls.length, before);
});
