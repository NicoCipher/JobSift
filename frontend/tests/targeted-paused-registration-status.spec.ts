import assert from "node:assert/strict";
import { createCipheriv } from "node:crypto";
import { test } from "@playwright/test";
import { NextRequest } from "next/server";
import { GET } from "../app/api/control/status/route";
import { OWNER_COOKIE, issueOwnerSession } from "../lib/owner-auth";
import { encryptProvisioningPayload } from "../lib/provisioning-crypto";

test("owner-only targeted registration adds a paused card proof without unlocking catalogue controls", async () => {
  const originalFetch = globalThis.fetch;
  const ownerSecret = Buffer.alloc(32, 13), key = Buffer.alloc(32, 14).toString("base64url");
  const vars = {
    JOBSIFT_GITHUB_TOKEN: "synthetic-github-token", JOBSIFT_PROVISIONING_KEY: key,
    JOBSIFT_REQUIRE_OWNER_AUTH: "1", JOBSIFT_OWNER_SESSION_SECRET: ownerSecret.toString("base64url"),
    JOBSIFT_OWNER_ACCESS_KEY_SHA256: "0".repeat(64), JOBSIFT_OPERATOR_CAPABILITY_SECRET: Buffer.alloc(32, 15).toString("base64url"),
  };
  const names = [...Object.keys(vars), "JOBSIFT_TARGETED_PAUSED_REGISTRATION_PIN", "JOBSIFT_CANONICAL_PROFILE_DISPLAY_PIN"];
  const old = names.map(name => process.env[name]);
  Object.assign(process.env, vars);
  const pin = { runId: "52001234567", headSha: "a".repeat(40), ref: "refs/heads/diagnostic/manual-direct-registration-dec26",
    attempt: 1, repositoryId: "1356268330", ownerId: "155632225", workflow: ".github/workflows/operator-client-provision.yml",
    requestId: "01234567-89ab-4cde-8fab-0123456789ab", requestSha256: "b".repeat(64),
    clientName: "Synthetic registered client", spreadsheetId: "synthetic-file", sheetId: 0,
    tabName: "Sheet1", headerSha256: "c".repeat(64) };
  const actor = { id: 155632225, login: "NicoCipher" };
  const repo = { id: 1356268330, full_name: "NicoCipher/JobSift", owner: actor };
  const targetRun = { id: Number(pin.runId), run_attempt: 1, head_sha: pin.headSha,
    head_branch: pin.ref.slice(11), path: pin.workflow, event: "workflow_dispatch", status: "completed", conclusion: "success",
    repository: repo, head_repository: repo, actor, triggering_actor: actor, updated_at: "2026-12-26T20:00:00Z" };
  const job = (id: number, name: string) => ({ id, name, run_id: Number(pin.runId), run_attempt: 1,
    head_sha: pin.headSha, status: "completed", conclusion: "success",
    steps: [{ name: "Validate pinned scope and perform one registration", status: "completed", conclusion: "success" }] });
  const sealed = encryptProvisioningPayload(key, JSON.stringify({
    schema_version: "paused-registration-receipt-v1", operation: "register_paused_client", request_id: pin.requestId,
    request_sha256: pin.requestSha256, run_id: pin.runId, run_attempt: 1, head_sha: pin.headSha,
    catalogue_complete: false, controls_available: false,
    result: { profile_id: "0123456789abcdef", client_name: pin.clientName, destination_name: pin.clientName + " Jobs",
      profile_status: "paused", daily_limit: 1, delivery_mode: "review", sheet_status: "ready", brief_revision: 1,
      spreadsheet_id: pin.spreadsheetId, sheet_id: pin.sheetId, tab_name: pin.tabName, header_sha256: pin.headerSha256 },
  }));
  const marker = "JOBSIFT_PAUSED_REGISTRATION_RECEIPT_CIPHERTEXT=" + sealed + "\nMANUAL_REGISTRATION=REGISTERED_PAUSED_REVIEW_ONLY";
  const canonical = { runId: "52001234568", headSha: "d".repeat(40), profileId: "bbbbbbbbbbbbbbbb", clientName: "Synthetic original client", destinationName: "Original synthetic sheet", pinSha256: "e".repeat(64) };
  const canonicalBranch = "diagnostic/canonical-profile-once-dec27";
  const canonicalWorkflow = ".github/workflows/client-delivery-control.yml";
  const canonicalObserved = "2026-12-26T22:00:00Z";
  const iv = Buffer.alloc(12, 7), cipher = createCipheriv("aes-256-gcm", Buffer.from(key,"base64url"), iv);
  cipher.setAAD(Buffer.from(`jobsift-canonical-profile-display-v1:${canonical.runId}:1:${canonical.headSha}:${canonical.profileId}`));
  const encrypted = Buffer.concat([cipher.update(JSON.stringify({schema_version:"operator-state-v1", display_only:true, catalogue_complete:false, controls_available:false, database:"jobsift", role:"neondb_owner", workflow:canonicalWorkflow,run_id:canonical.runId,run_attempt:1,head_sha:canonical.headSha,pin_sha256:canonical.pinSha256,observed_at:canonicalObserved,truncated:true,profiles:[{profile_id:canonical.profileId,client_name:canonical.clientName,destination_name:canonical.destinationName,profile_status:"active",delivery_mode:"review",daily_quota:1,sheet_status:"ready",operator_managed:false,delivered_today:null,pending_batch:null}]})),cipher.final()]);
  const canonicalMarker = "JOBSIFT_CANONICAL_PROFILE_DISPLAY_CIPHERTEXT=v1." + [iv,encrypted,cipher.getAuthTag()].map(x=>x.toString("base64url")).join(".");

  let inventoryRun = 9001, observed = "2026-12-26T19:00:00Z", targetedCalls = 0, totalCalls = 0;
  let denied: "metadata" | "logs" | null = null;
  const targetProfile = (sheetUrl: string, privateLabels = true) => ({
    profile_id: "0123456789abcdef", profile_status: "paused", operator_managed: true,
    private_labels: privateLabels, client_name: null, destination_name: null,
    sheet_ciphertext: encryptProvisioningPayload(key, JSON.stringify({
      profile_id: "0123456789abcdef", sheet_url: sheetUrl,
      client_name: pin.clientName, destination_name: pin.clientName + " Jobs",
    })),
  });
  const exactSheetUrl = "https://docs.google.com/spreadsheets/d/" + pin.spreadsheetId + "/edit#gid=" + pin.sheetId;
  const ordinaryProfile = { profile_id: "ffffffffffffffff", profile_status: "paused", operator_managed: true,
    client_name: "Existing client", destination_name: "Existing Sheet" };
  let snapshotProfiles: unknown[] = [ordinaryProfile];
  let snapshotTruncated = false;
  globalThis.fetch = async input => {
    totalCalls++;
    const url = String(input);
    if (url.endsWith("/actions/runs/" + canonical.runId)) return Response.json({id:Number(canonical.runId),run_attempt:1,head_sha:canonical.headSha,head_branch:canonicalBranch,path:canonicalWorkflow,event:"workflow_dispatch",status:"completed",conclusion:"success",repository:repo,head_repository:repo,actor,triggering_actor:actor});
    if (url.endsWith("/actions/runs/" + canonical.runId + "/attempts/1/jobs?per_page=100")) {
      const canonicalJob = (id:number,name:string,conclusion:string)=>({id,name,conclusion,status:"completed",run_id:Number(canonical.runId),run_attempt:1,head_sha:canonical.headSha,steps:[{name:"Read one canonical profile",status:"completed",conclusion:"success"}]});
      return Response.json({total_count:3,jobs:[canonicalJob(7771,"canonical-display-once","success"),canonicalJob(7772,"control","skipped"),canonicalJob(7773,"canonical-display-held","skipped")]});
    }
    if (url.endsWith("/actions/jobs/7771/logs")) return new Response(canonicalMarker);
    if (url.endsWith("/actions/runs/" + pin.runId)) { targetedCalls++; return denied === "metadata" ? new Response(null, { status: 403 }) : Response.json(targetRun); }
    if (url.endsWith("/actions/runs/" + pin.runId + "/attempts/1/jobs?per_page=100")) {
      targetedCalls++; return Response.json({ total_count: 2, jobs: [job(11, "native-rehearsal"), job(12, "register-once")] });
    }
    if (url.endsWith("/actions/jobs/12/logs")) { targetedCalls++; return denied === "logs" ? new Response(null, { status: 403 }) : new Response(marker); }
    if (url.includes("/runs?per_page=8")) {
      return Response.json({ workflow_runs: url.includes("/refresh-live-inventory.yml/") ? [{
        id: inventoryRun, run_number: inventoryRun, event: "workflow_dispatch", status: "completed",
        conclusion: "success", created_at: observed, updated_at: observed,
      }] : [] });
    }
    if (url.includes("/actions/workflows/")) return Response.json({ name: "Fixture", state: "active" });
    if (url.includes("/actions/runs/" + inventoryRun + "/jobs?")) {
      return Response.json({ jobs: [{ id: inventoryRun, name: "operator-snapshot", status: "completed" }] });
    }
    if (url.endsWith("/actions/jobs/" + inventoryRun + "/logs")) {
      return new Response("JOBSIFT_OPERATOR_STATE=" + JSON.stringify({
        schema_version: "operator-state-v1", observed_at: observed, truncated: snapshotTruncated,
        profiles: snapshotProfiles,
      }));
    }
    throw new Error("Unexpected call");
  };
  const route = "http://localhost:3000/api/control/status";
  const signed = new NextRequest(route, { headers: { cookie: OWNER_COOKIE + "=" + issueOwnerSession(ownerSecret) } });
  async function read() {
    const response = await GET(signed);
    assert.equal(response.status, 200);
    return (await response.json()).data;
  }
  try {
    process.env.JOBSIFT_TARGETED_PAUSED_REGISTRATION_PIN = JSON.stringify(pin);
    assert.equal((await GET(new NextRequest(route))).status, 401);
    assert.equal(totalCalls, 0);
    delete process.env.JOBSIFT_TARGETED_PAUSED_REGISTRATION_PIN;
    const unchanged = await read();
    assert.equal(unchanged.operator_snapshot.complete, true);
    assert.equal(unchanged.control_ready, true);
    assert.equal(Object.hasOwn(unchanged, "targeted_paused_registration"), false);
    assert.equal(targetedCalls, 0);
    process.env.JOBSIFT_TARGETED_PAUSED_REGISTRATION_PIN = JSON.stringify(pin);
    const targeted = await read();
    assert.equal(targetedCalls, 3);
    assert.equal(targeted.targeted_paused_registration.profile.client_name, pin.clientName);
    assert.equal(targeted.targeted_paused_registration.profile.profile_status, "paused");
    assert.equal(targeted.control_ready, false);
    assert.equal(targeted.operator_snapshot.complete, false);
    assert.equal(targeted.operator_snapshot.profiles.length, 1);
    assert.equal(targeted.operator_snapshot.profiles[0].control_capability, null);
    assert.equal(JSON.stringify(targeted).includes(pin.spreadsheetId), false);
    assert.equal(Object.hasOwn(targeted.targeted_paused_registration.profile, "control_capability"), false);
    process.env.JOBSIFT_TARGETED_PAUSED_REGISTRATION_PIN = JSON.stringify({ ...pin, attempt: 2 });
    const invalid = await read();
    assert.equal(targetedCalls, 3);
    assert.equal(invalid.operator_snapshot.complete, false);
    assert.equal(invalid.control_ready, false);
    assert.equal(invalid.operator_snapshot.profiles[0].control_capability, null);
    assert.equal(invalid.operator_snapshot.profiles[0].sheet_handle, null);
    assert.equal(Object.hasOwn(invalid, "targeted_paused_registration"), false);
    process.env.JOBSIFT_TARGETED_PAUSED_REGISTRATION_PIN = JSON.stringify(pin);
    for (const failure of ["metadata", "logs"] as const) {
      denied = failure;
      const unavailable = await read();
      assert.equal(unavailable.operator_snapshot.complete, false);
      assert.equal(unavailable.control_ready, false);
      assert.equal(unavailable.operator_snapshot.profiles[0].control_capability, null);
      assert.equal(unavailable.operator_snapshot.profiles[0].sheet_handle, null);
      assert.equal(Object.hasOwn(unavailable, "targeted_paused_registration"), false);
    }
    denied = null;
    inventoryRun += 1;
    observed = "2026-12-26T21:00:00Z";
    for (const profiles of [
      [ordinaryProfile],
      [targetProfile(exactSheetUrl, false)],
      [targetProfile(exactSheetUrl.replace("#gid=0", "#gid=1"))],
      [targetProfile(exactSheetUrl), targetProfile(exactSheetUrl)],
    ]) {
      snapshotProfiles = profiles;
      const incomplete = await read();
      assert.equal(incomplete.operator_snapshot.complete, false);
      assert.equal(incomplete.control_ready, false);
      assert.equal(incomplete.targeted_paused_registration.profile.client_name, pin.clientName);
      assert.equal(incomplete.operator_snapshot.profiles[0].control_capability, null);
      assert.equal(incomplete.operator_snapshot.profiles[0].sheet_handle, null);
    }
    snapshotProfiles = [ordinaryProfile, targetProfile(exactSheetUrl)];
    snapshotTruncated = true;
    const truncated = await read();
    assert.equal(truncated.operator_snapshot.truncated, true);
    assert.equal(truncated.operator_snapshot.complete, false);
    assert.equal(truncated.control_ready, false);
    assert.equal(truncated.targeted_paused_registration.profile.client_name, pin.clientName);
    assert.equal(truncated.operator_snapshot.profiles[1].control_capability, null);
    assert.equal(truncated.operator_snapshot.profiles[1].sheet_handle, null);
    snapshotTruncated = false;
    const superseded = await read();
    assert.equal(superseded.operator_snapshot.complete, true);
    assert.equal(superseded.control_ready, true);
    assert.equal(Object.hasOwn(superseded, "targeted_paused_registration"), false);
    assert.ok(superseded.operator_snapshot.profiles[1].control_capability);
    assert.ok(superseded.operator_snapshot.profiles[1].sheet_handle);
    // The separate protected registration stays read-only in canonical mode.
    // An invalid/unavailable canonical receipt must not force ordinary catalogue reads.
    process.env.JOBSIFT_CANONICAL_PROFILE_DISPLAY_PIN = "invalid fixture pin";
    const priorOrdinary = totalCalls - targetedCalls;
    const separate = await read();
    assert.equal(separate.canonical_display_only, true);
    assert.equal(separate.control_ready, false);
    assert.equal(separate.operator_snapshot.complete, false);
    assert.equal(separate.operator_snapshot.truncated, true);
    assert.deepEqual(separate.operator_snapshot.profiles, []);
    assert.equal(separate.targeted_paused_registration.profile.client_name, pin.clientName);
    assert.equal(separate.targeted_paused_registration.observed_at, targetRun.updated_at);
    assert.equal(JSON.stringify(separate).includes(pin.spreadsheetId), false);
    assert.equal(totalCalls - targetedCalls, priorOrdinary);
    process.env.JOBSIFT_CANONICAL_PROFILE_DISPLAY_PIN = JSON.stringify(canonical);
    const beforeDual = totalCalls;
    const both = await read();
    assert.equal(totalCalls - beforeDual, 6);
    assert.equal(both.canonical_profile_display.profile.client_name, canonical.clientName);
    assert.equal(both.targeted_paused_registration.profile.client_name, pin.clientName);
    assert.equal(both.control_ready, false);
    assert.deepEqual(both.operator_snapshot.profiles, []);
    assert.equal(both.operator_snapshot.complete, false);
    assert.equal(Object.hasOwn(both.canonical_profile_display.profile,"control_capability"), false);
    assert.equal(Object.hasOwn(both.targeted_paused_registration.profile,"control_capability"), false);
    delete process.env.JOBSIFT_CANONICAL_PROFILE_DISPLAY_PIN;
    process.env.JOBSIFT_TARGETED_PAUSED_REGISTRATION_PIN = " ";
    snapshotProfiles = [ordinaryProfile];
    const blank = await read();
    assert.equal(blank.operator_snapshot.complete, true);
    assert.equal(blank.control_ready, true);
  } finally {
    globalThis.fetch = originalFetch;
    names.forEach((name, index) => { if (old[index] === undefined) delete process.env[name]; else process.env[name] = old[index]; });
  }
});
