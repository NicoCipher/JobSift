import assert from "node:assert/strict";
import test from "node:test";
import { registerHooks } from "node:module";
registerHooks({ resolve(specifier, context, nextResolve) {
  if (specifier === "./provisioning-crypto") return nextResolve(specifier + ".ts", context);
  return nextResolve(specifier, context);
}});
const { readTargetedPausedRegistration } = await import("../../lib/targeted-paused-registration-receipt.ts");
const { encryptProvisioningPayload } = await import("../../lib/provisioning-crypto.ts");
const key = Buffer.alloc(32, 16).toString("base64url");
const expected = {
  runId: "12345", headSha: "a".repeat(40), requestId: "01234567-89ab-4cde-8fab-0123456789ab",
  requestSha256: "b".repeat(64), clientName: "Synthetic private client", spreadsheetId: "synthetic-file",
  sheetId: 0, tabName: "Sheet1", headerSha256: "c".repeat(64),
};
const run = {
  id: expected.runId, headSha: expected.headSha, runAttempt: 1,
  headBranch: "diagnostic/manual-direct-registration-dec26", event: "workflow_dispatch",
  conclusion: "success", repositoryId: "1356268330", actorId: "155632225",
};
const receipt = {
  schema_version: "paused-registration-receipt-v1", operation: "register_paused_client",
  request_id: expected.requestId, request_sha256: expected.requestSha256,
  run_id: expected.runId, run_attempt: 1, head_sha: expected.headSha,
  catalogue_complete: false, controls_available: false,
  result: {
    client_name: expected.clientName, destination_name: expected.clientName + " Jobs",
    profile_id: "0123456789abcdef", profile_status: "paused", delivery_mode: "review", daily_limit: 1,
    sheet_status: "ready", brief_revision: 1, spreadsheet_id: expected.spreadsheetId,
    sheet_id: expected.sheetId, tab_name: expected.tabName, header_sha256: expected.headerSha256,
  },
};
const log = (value = receipt) => "2026-12-26T20:00:00Z JOBSIFT_PAUSED_REGISTRATION_RECEIPT_CIPHERTEXT=" +
  encryptProvisioningPayload(key, JSON.stringify(value)) + "\nMANUAL_REGISTRATION=REGISTERED_PAUSED_REVIEW_ONLY";
const valid = () => readTargetedPausedRegistration(log(), key, expected, run);
test("exact encrypted paused receipt confirms only one profile, never global controls or private Sheet ID", () => {
  const result = valid();
  assert.deepEqual(result, {
    kind: "targeted_paused_registration", request_id: expected.requestId,
    profile: { profile_id: "0123456789abcdef", client_name: expected.clientName, destination_name: expected.clientName + " Jobs",
      profile_status: "paused", delivery_mode: "review", daily_quota: 1, sheet_status: "ready" },
    catalogue_complete: false, controls_available: false,
  });
  assert.equal(JSON.stringify(result).includes(expected.spreadsheetId), false);
  assert.equal(Object.hasOwn(result.profile, "control_capability"), false);
});
test("wrong run, duplicate, uncertain commit, tampered request or active receipt cannot be displayed", () => {
  for (const changes of [{ id: "other" }, { runAttempt: 2 }, { conclusion: "failure" }, { event: "push" },
    { headSha: "f".repeat(40) }, { repositoryId: "other" }, { actorId: "other" }]) {
    assert.equal(readTargetedPausedRegistration(log(), key, expected, { ...run, ...changes }), null);
  }
  for (const body of [
    log() + "\n" + log(), log() + "\nMANUAL_REGISTRATION_STAGE=COMMIT_UNCONFIRMED",
    log().replace("REGISTERED_PAUSED_REVIEW_ONLY", "HELD_OR_UNCONFIRMED_NO_RETRY"),
    log({ ...receipt, request_sha256: "e".repeat(64) }),
    log({ ...receipt, catalogue_complete: true }),
    log({ ...receipt, result: { ...receipt.result, profile_status: "active" } }),
    log({ ...receipt, result: { ...receipt.result, spreadsheet_id: "foreign" } }),
  ]) assert.equal(readTargetedPausedRegistration(body, key, expected, run), null);
  assert.equal(readTargetedPausedRegistration(log(), Buffer.alloc(32, 15).toString("base64url"), expected, run), null);
});
