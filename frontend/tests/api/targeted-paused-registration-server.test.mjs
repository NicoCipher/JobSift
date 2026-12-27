import assert from "node:assert/strict";
import test from "node:test";
import { registerHooks } from "node:module";
registerHooks({ resolve(specifier, context, nextResolve) {
  if (["./targeted-paused-registration-receipt", "./provisioning-crypto"].includes(specifier)) {
    return nextResolve(specifier + ".ts", context);
  }
  return nextResolve(specifier, context);
}});
const { readPinnedTargetedRegistration } = await import("../../lib/targeted-paused-registration-server.ts");
const { encryptProvisioningPayload } = await import("../../lib/provisioning-crypto.ts");

const key = Buffer.alloc(32, 18).toString("base64url"), token = "synthetic-private-token";
const pin = { runId: "52001234567", headSha: "a".repeat(40), ref: "refs/heads/diagnostic/manual-direct-registration-dec26",
  attempt: 1, repositoryId: "1356268330", ownerId: "155632225", workflow: ".github/workflows/operator-client-provision.yml",
  requestId: "01234567-89ab-4cde-8fab-0123456789ab", requestSha256: "b".repeat(64),
  clientName: "Synthetic client", spreadsheetId: "synthetic-file", sheetId: 0, tabName: "Sheet1", headerSha256: "c".repeat(64) };
const owner = { id: 155632225, login: "NicoCipher" };
const repo = { id: 1356268330, full_name: "NicoCipher/JobSift", owner };
const run = { id: Number(pin.runId), run_attempt: 1, head_sha: pin.headSha, head_branch: pin.ref.slice(11),
  path: pin.workflow, event: "workflow_dispatch", status: "completed", conclusion: "success",
  repository: repo, head_repository: repo, actor: owner, triggering_actor: owner, updated_at: "2026-12-26T20:00:00Z" };
const job = (id, name) => ({ id, name, run_id: Number(pin.runId), run_attempt: 1, head_sha: pin.headSha,
  status: "completed", conclusion: "success", steps: [{ name: "Validate pinned scope and perform one registration", status: "completed", conclusion: "success" }] });
const jobs = { total_count: 2, jobs: [job(11, "native-rehearsal"), job(12, "register-once")] };
const receipt = { schema_version: "paused-registration-receipt-v1", operation: "register_paused_client", request_id: pin.requestId,
  request_sha256: pin.requestSha256, run_id: pin.runId, run_attempt: 1, head_sha: pin.headSha, catalogue_complete: false, controls_available: false,
  result: { client_name: pin.clientName, destination_name: pin.clientName + " Jobs", profile_id: "0123456789abcdef",
    profile_status: "paused", delivery_mode: "review", daily_limit: 1, sheet_status: "ready", brief_revision: 1,
    spreadsheet_id: pin.spreadsheetId, sheet_id: pin.sheetId, tab_name: pin.tabName, header_sha256: pin.headerSha256 } };
const marker = "JOBSIFT_PAUSED_REGISTRATION_RECEIPT_CIPHERTEXT=" + encryptProvisioningPayload(key, JSON.stringify(receipt)) +
  "\nMANUAL_REGISTRATION=REGISTERED_PAUSED_REVIEW_ONLY";
const prefix = "https://api.github.com/repos/NicoCipher/JobSift/actions/";
const redirect = "https://synthetic.blob.core.windows.net/fixture?private=token";
function fixture({ runResponse = run, jobResponse = jobs, logResponse = marker, redirectTo = null } = {}) {
  const calls = [];
  return { calls, fetcher: async (url, init) => {
    calls.push({ url, init });
    assert.equal(init.method, "GET");
    assert.equal(init.credentials, "omit");
    assert.equal(init.cache, "no-store");
    if (url === prefix + "runs/" + pin.runId) return Response.json(runResponse);
    if (url === prefix + "runs/" + pin.runId + "/attempts/1/jobs?per_page=100") return Response.json(jobResponse);
    if (url === prefix + "jobs/12/logs") return redirectTo ? new Response(null, { status: 302, headers: { location: redirectTo } }) : new Response(logResponse);
    if (url === redirect) return new Response(logResponse);
    throw new Error("Unexpected request");
  }};
}
const read = (fetcher, rawPin = JSON.stringify(pin)) => readPinnedTargetedRegistration({
  rawPin, githubToken: token, provisioningKey: key, fetcher,
});
test("default off/invalid pin emits no data or calls", async () => {
  const f = fixture();
  for (const raw of ["", "{}", JSON.stringify({ ...pin, attempt: 2 }), JSON.stringify({ ...pin, ref: "other" })]) {
    assert.equal(await read(f.fetcher, raw), null);
  }
  assert.deepEqual(f.calls, []);
});
test("one exact successful native and register job, bounded logs and unauthenticated redirect", async () => {
  for (const redirectTo of [null, redirect]) {
    const f = fixture({ redirectTo });
    const result = await read(f.fetcher);
    assert.equal(result.receipt.profile.client_name, pin.clientName);
    assert.equal(result.receipt.profile.profile_status, "paused");
    assert.equal(result.receipt.controls_available, false);
    assert.equal(result.confirmedRunUpdatedAt, run.updated_at);
    assert.equal(f.calls.length, redirectTo ? 4 : 3);
    for (const call of f.calls.slice(0, 3)) assert.equal(call.init.headers.Authorization, "Bearer " + token);
    if (redirectTo) {
      assert.equal(new Headers(f.calls[3].init.headers).has("authorization"), false);
      assert.equal(f.calls[3].init.redirect, "error");
      assert.equal(f.calls[3].init.referrerPolicy, "no-referrer");
    }
  }
});
test("wrong run/job, incomplete native rehearsal, foreign redirect, oversized or ambiguous logs hold", async () => {
  for (const changes of [{ run_attempt: 2 }, { head_sha: "d".repeat(40) }, { conclusion: "failure" },
    { actor: { id: 1 } }, { path: "wrong" }, { head_repository: { id: 1 } }]) {
    const f = fixture({ runResponse: { ...run, ...changes } });
    assert.equal(await read(f.fetcher), null);
    assert.equal(f.calls.length, 1);
  }
  for (const response of [
    { ...jobs, total_count: 3 }, { total_count: 2, jobs: [jobs.jobs[1], jobs.jobs[1]] },
    { total_count: 2, jobs: [{ ...jobs.jobs[0], conclusion: "failure" }, jobs.jobs[1]] },
    { total_count: 2, jobs: [jobs.jobs[0], { ...jobs.jobs[1], steps: [] }] },
  ]) {
    const f = fixture({ jobResponse: response });
    assert.equal(await read(f.fetcher), null);
    assert.equal(f.calls.length, 2);
  }
  const foreign = fixture({ redirectTo: "https://foreign.invalid/log" });
  assert.equal(await read(foreign.fetcher), null);
  assert.equal(foreign.calls.length, 3);
  for (const logResponse of [marker + "\n" + marker, "x".repeat(1024 * 1024 + 1), marker.replace("REGISTERED_PAUSED_REVIEW_ONLY", "HELD_OR_UNCONFIRMED_NO_RETRY")]) {
    const f = fixture({ logResponse });
    assert.equal(await read(f.fetcher), null);
    assert.equal(f.calls.length, 3);
  }
});
