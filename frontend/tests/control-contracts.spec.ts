import { test, expect } from "@playwright/test";
import sodium from "libsodium-wrappers";
import {
  encryptGithubActionSecret,
  InvalidGithubActionsPublicKeyError,
} from "../lib/github-secret";
import {
  canonicalTimeZone,
  validBatchId,
  validGenerationId,
  validRemovedOrdinals,
} from "../lib/control-validation";
import {
  issueOperatorCapability,
  verifyOperatorCapability,
} from "../lib/operator-capability";
import { issueSheetHandle, readSheetHandle } from "../lib/sheet-handle";
import { isOperatorProfileAllowed, parseOperatorProfiles } from "../lib/operator-profiles";
import {
  describeProvisioningSyncFailure,
  ProvisioningSyncError,
} from "../lib/provisioning-sync-error";

test("onboarding secret-sync diagnostics identify the failing GitHub stage safely", () => {
  const writeDenied = describeProvisioningSyncFailure(
    new ProvisioningSyncError("GITHUB_SECRET_WRITE_FAILED", 403),
  );
  expect(writeDenied).toMatchObject({
    code: "GITHUB_SECRET_WRITE_FAILED",
    stage: "secret_write",
    httpStatus: 403,
  });
  expect(writeDenied.message).toContain("HTTP 403");
  expect(writeDenied.message).not.toContain("encrypted_value");

  const publicKeyDenied = describeProvisioningSyncFailure(
    new ProvisioningSyncError("GITHUB_PUBLIC_KEY_REQUEST_FAILED", 401),
  );
  expect(publicKeyDenied).toMatchObject({
    code: "GITHUB_PUBLIC_KEY_REQUEST_FAILED",
    stage: "public_key_fetch",
    httpStatus: 401,
  });
  expect(publicKeyDenied.message).toContain("HTTP 401");

  const malformedPublicKey = describeProvisioningSyncFailure(
    new ProvisioningSyncError("GITHUB_PUBLIC_KEY_RESPONSE_INVALID"),
  );
  expect(malformedPublicKey).toMatchObject({
    code: "GITHUB_PUBLIC_KEY_RESPONSE_INVALID",
    stage: "public_key_validation",
  });

  const invalidKey = describeProvisioningSyncFailure(
    new ProvisioningSyncError("PROVISIONING_KEY_INVALID"),
  );
  expect(invalidKey).toMatchObject({
    code: "PROVISIONING_KEY_INVALID",
    stage: "provisioning_key_validation",
  });
  expect(invalidKey.message).toContain("JOBSIFT_PROVISIONING_KEY");

  const unexpected = describeProvisioningSyncFailure(new Error("sensitive detail"));
  expect(unexpected).toMatchObject({
    code: "GITHUB_SYNC_UNEXPECTED",
    stage: "unknown",
  });
  expect(unexpected.message).not.toContain("sensitive detail");
});

test("GitHub provisioning secrets are encrypted with libsodium sealed boxes", async () => {
  await sodium.ready;
  const keypair = sodium.crypto_box_keypair();
  const publicKey = sodium.to_base64(
    keypair.publicKey,
    sodium.base64_variants.ORIGINAL,
  );
  const encrypted = await encryptGithubActionSecret(
    "test-provisioning-secret",
    publicKey,
  );
  const opened = sodium.crypto_box_seal_open(
    sodium.from_base64(encrypted, sodium.base64_variants.ORIGINAL),
    keypair.publicKey,
    keypair.privateKey,
  );
  expect(sodium.to_string(opened)).toBe("test-provisioning-secret");

  await expect(
    encryptGithubActionSecret("test", "not-valid-base64!"),
  ).rejects.toBeInstanceOf(InvalidGithubActionsPublicKeyError);
  await expect(
    encryptGithubActionSecret(
      "test",
      sodium.to_base64(new Uint8Array(8), sodium.base64_variants.ORIGINAL),
    ),
  ).rejects.toBeInstanceOf(InvalidGithubActionsPublicKeyError);
});

test("control validation canonicalizes timezones and generated batch IDs", () => {
  expect(canonicalTimeZone("america/new_york")).toBe("America/New_York");
  expect(canonicalTimeZone(" Africa/Lagos ")).toBe("Africa/Lagos");
  expect(canonicalTimeZone("\"; echo pwned; #")).toBeNull();
  expect(validBatchId("01234567-89ab-5cde-8fab-0123456789ab")).toBe(true);
  expect(validBatchId("\"; echo pwned; #")).toBe(false);
  expect(validGenerationId("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")).toBe(true);
  expect(validGenerationId("01234567-89ab-5cde-8fab-0123456789ab")).toBe(false);
  expect(validRemovedOrdinals("")).toBe(true);
  expect(validRemovedOrdinals("1")).toBe(true);
  expect(validRemovedOrdinals("1,2,17")).toBe(true);
  expect(validRemovedOrdinals("\\d")).toBe(false);
  expect(validRemovedOrdinals("1,0x2")).toBe(false);
});

test("operator profile catalogue rejects unlisted production controls", () => {
  const raw = JSON.stringify([
    {
      profile_id: "AD763A0336D92204",
      client_name: "Paying Client",
      destination_name: "Client Jobs",
    },
    {
      profile_id: "ad763a0336d92204",
      client_name: "Duplicate",
      destination_name: "Ignored",
    },
    {
      profile_id: "not-a-profile",
      client_name: "Invalid",
      destination_name: "Ignored",
    },
  ]);
  expect(parseOperatorProfiles(raw)).toEqual([
    {
      profile_id: "ad763a0336d92204",
      client_name: "Paying Client",
      destination_name: "Client Jobs",
    },
  ]);
  expect(isOperatorProfileAllowed(raw, "ad763a0336d92204")).toBe(true);
  expect(isOperatorProfileAllowed(raw, "0123456789abcdef")).toBe(false);
  expect(isOperatorProfileAllowed(undefined, "0123456789abcdef")).toBe(false);
});

test("control API rejects unconfigured, invalid, and cross-origin mutations", async ({ request }) => {
  const unconfigured = await request.post("/api/control/dispatch", {
    data: {
      command: "inventory-refresh",
      workday_targets: "1",
      workday_detail_concurrency: "4",
    },
  });
  expect(unconfigured.status()).toBe(503);

  const invalidYieldBudget = await request.post("/api/control/dispatch", {
    data: {
      command: "inventory-refresh",
      workday_targets: "1",
      workday_detail_concurrency: "4",
      yield_extra_budget: "999",
    },
  });
  expect(invalidYieldBudget.status()).toBe(400);

  const invalidProfile = await request.post("/api/control/dispatch", {
    data: {
      command: "client-control",
      operation: "pause",
      profile_id: "not-a-control-id",
    },
  });
  expect(invalidProfile.status()).toBe(400);

  const maliciousTimezone = await request.post("/api/control/dispatch", {
    data: {
      command: "client-control",
      operation: "set-timezone",
      profile_id: "0123456789abcdef",
      timezone: "\"; echo pwned; #",
    },
  });
  expect(maliciousTimezone.status()).toBe(403);

  const maliciousBatch = await request.post("/api/control/dispatch", {
    data: {
      command: "client-control",
      operation: "release-batch",
      profile_id: "0123456789abcdef",
      batch_id: "\"; echo pwned; #",
    },
  });
  expect(maliciousBatch.status()).toBe(403);

  const crossOrigin = await request.post("/api/control/dispatch", {
    headers: { Origin: "https://example.invalid" },
    data: {
      command: "inventory-refresh",
      workday_targets: "1",
      workday_detail_concurrency: "4",
    },
  });
  expect(crossOrigin.status()).toBe(403);
});

test("operator control capabilities are profile-bound and short-lived", () => {
  const capability = issueOperatorCapability(
    "server-secret",
    "ad763a0336d92204",
    1_000_000_000_000,
  );
  expect(capability).not.toBeNull();
  expect(
    verifyOperatorCapability(
      "server-secret",
      "ad763a0336d92204",
      capability ?? "",
      1_000_000_010_000,
    ),
  ).toBe(true);
  expect(
    verifyOperatorCapability(
      "server-secret",
      "0123456789abcdef",
      capability ?? "",
      1_000_000_010_000,
    ),
  ).toBe(false);
  expect(
    verifyOperatorCapability(
      "server-secret",
      "ad763a0336d92204",
      capability ?? "",
      1_000_000_400_001,
    ),
  ).toBe(false);
});

test("Sheet handles hide physical identifiers and expire", () => {
  const url = "https://docs.google.com/spreadsheets/d/private-sheet-id/edit#gid=17";
  const handle = issueSheetHandle(
    "server-secret",
    "ad763a0336d92204",
    url,
    1_000_000_000_000,
  );
  expect(handle).not.toBeNull();
  expect(handle).not.toContain("private-sheet-id");
  expect(handle).not.toContain("gid=17");
  expect(
    readSheetHandle(
      "server-secret",
      handle ?? "",
      1_000_000_010_000,
    ),
  ).toEqual({
    profile_id: "ad763a0336d92204",
    sheet_url: url,
  });
  expect(
    readSheetHandle(
      "server-secret",
      handle ?? "",
      1_000_000_700_001,
    ),
  ).toBeNull();
});
