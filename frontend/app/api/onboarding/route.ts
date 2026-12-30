import { randomUUID } from "node:crypto";
import { OWNER_COOKIE, isOwner, ownerAuthConfigured, ownerApiGuard, validOwnerLoginOrigin } from "../../../lib/owner-auth";
import { verifyOperatorCapability, operatorCapabilityKey } from "../../../lib/operator-capability";
import { onboardingCountryCodes } from "../../../lib/onboarding-countries";
import { googleOwnerProofConfig, preparationHeaderSha256, verifyPreparationWitness } from "../../../lib/google-sheet-owner-server";
import { GOOGLE_DELIVERY_FIELDS, exactV2DeliveryLayout, hasDeliveredOnHeader, parseSheetUrl } from "../../../lib/google-sheet-owner-access";
import {
  decryptProvisioningPayload,
  encryptProvisioningPayload,
  validProvisioningKey,
} from "../../../lib/provisioning-crypto";
import { NextRequest, NextResponse } from "next/server";
import {
  encryptGithubActionSecret,
  InvalidGithubActionsPublicKeyError,
} from "../../../lib/github-secret";
import {
  describeProvisioningSyncFailure,
  ProvisioningSyncError,
} from "../../../lib/provisioning-sync-error";

export const dynamic = "force-dynamic";

const owner = "NicoCipher";
const repo = "JobSift";
const workflow = "operator-client-provision.yml";
const healthWorkflow = "operator-health-check.yml";
const titlePrefix = "Provision operator client · ";
const healthTitlePrefix = "JobSift backend health · ";
const allowedOperations = new Set(["health_check", "inspect_sheet", "create_client", "update_sheet"]);

type GithubRun = {
  id: number;
  event?: string;
  head_branch?: string;
  run_attempt?: number;
  status: string;
  conclusion: string | null;
  display_title?: string | null;
  html_url?: string | null;
  run_number?: number | null;
  created_at?: string | null;
  updated_at?: string | null;
  completed_at?: string | null;
};

function token() {
  return process.env.JOBSIFT_GITHUB_TOKEN?.trim() ?? "";
}

function provisioningKey() {
  return process.env.JOBSIFT_PROVISIONING_KEY?.trim() ?? "";
}

function response(data: unknown, status = 200, traceId?: string) {
  const body = traceId && data && typeof data === "object" && !Array.isArray(data)
    ? { ...(data as Record<string, unknown>), meta: { trace_id: traceId } }
    : data;
  return NextResponse.json(body, {
    status,
    headers: {
      "Cache-Control": "no-store",
      ...(traceId ? { "X-JobSift-Trace-Id": traceId } : {}),
    },
  });
}

function invalid(message: string, traceId?: string) {
  return response({ error: { code: "VALIDATION_ERROR", message } }, 400, traceId);
}

function clean(value: unknown, max: number) {
  return typeof value === "string" ? value.trim().slice(0, max) : "";
}

function validTimeZone(value: string) {
  try {
    new Intl.DateTimeFormat("en-US", { timeZone: value }).format(new Date(0));
    return true;
  } catch {
    return false;
  }
}

function validRequestId(value: string) {
  return /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i.test(
    value,
  );
}

function boundedStrings(value: unknown, maxItems: number, maxLength: number) {
  if (!Array.isArray(value) || value.length > maxItems) return null;
  const strings = value.map((item) => clean(item, maxLength)).filter(Boolean);
  return strings.length === value.length ? strings : null;
}

function hostedProvisioningAdmissionAvailable(): boolean {
  // This is intentionally not an environment feature flag. The real hosted
  // operation authority and reservation/connector wiring do not exist yet.
  return false;
}

function sheetUpdateEnabled() {
  return process.env.JOBSIFT_OPERATOR_SHEET_UPDATE_ENABLED === "true" &&
    process.env.JOBSIFT_NEON_TRANSFER_GUARD === "true";
}

function exactString(value: unknown, maximum: number): value is string {
  return typeof value === "string" && value.length > 0 && value.length <= maximum && value.trim() === value;
}

function exactKeys(value: Record<string, unknown>, keys: string[]) {
  return Object.keys(value).length === keys.length && keys.every((key) => Object.hasOwn(value, key));
}

function validateSheetUpdate(source: Record<string, unknown>): Record<string, unknown> | null {
  if (!exactKeys(source, ["profile_id", "profile_capability", "expected_binding_sha256", "sheet"]) ||
      !exactString(source.profile_id, 16) || !/^[0-9a-f]{16}$/.test(source.profile_id) ||
      !exactString(source.profile_capability, 240) ||
      !verifyOperatorCapability(operatorCapabilityKey(), source.profile_id, source.profile_capability) ||
      !exactString(source.expected_binding_sha256, 64) || !/^[0-9a-f]{64}$/.test(source.expected_binding_sha256) ||
      !source.sheet || typeof source.sheet !== "object" || Array.isArray(source.sheet)) return null;
  const sheet = source.sheet as Record<string, unknown>;
  if (!exactKeys(sheet, ["url", "tab", "column_mapping"]) || !exactString(sheet.url, 2048) ||
      !exactString(sheet.tab, 120) || !sheet.column_mapping || typeof sheet.column_mapping !== "object" ||
      Array.isArray(sheet.column_mapping)) return null;
  if (!/^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/.test(sheet.url)) {
    try {
      const url = new URL(sheet.url);
      if (url.protocol !== "https:" || !["docs.google.com", "drive.google.com"].includes(url.hostname) ||
          url.username || url.password || url.port) return null;
    } catch { return null; }
  }
  const mapping = sheet.column_mapping as Record<string, unknown>;
  if (Object.keys(mapping).length > 20 || !["Job Title", "Company Name", "Job Link"].every((field) => Object.hasOwn(mapping, field)) ||
      Object.entries(mapping).some(([field, header]) => !exactString(field, 80) || !exactString(header, 200)) ||
      new Set(Object.values(mapping)).size !== Object.keys(mapping).length) return null;
  return { profile_id: source.profile_id, expected_binding_sha256: source.expected_binding_sha256,
    sheet: { url: sheet.url, tab: sheet.tab, column_mapping: mapping } };
}

function validatePayload(operation: string, raw: unknown): Record<string, unknown> | null {
  if (operation === "health_check") {
    return raw && typeof raw === "object" && !Array.isArray(raw) && Object.keys(raw).length === 0
      ? {}
      : null;
  }
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
  const source = raw as Record<string, unknown>;

  if (operation === "update_sheet") return validateSheetUpdate(source);

  if (operation === "inspect_sheet") {
    const sheetUrl = clean(source.sheet_url, 2048);
    const tab = clean(source.tab, 120);
    if (!sheetUrl || !tab) return null;
    return { sheet_url: sheetUrl, tab };
  }

  if (operation !== "create_client") return null;
  const clientName = clean(source.client_name, 120);
  const criteria =
    source.criteria && typeof source.criteria === "object" && !Array.isArray(source.criteria)
      ? (source.criteria as Record<string, unknown>)
      : null;
  const sheet =
    source.sheet && typeof source.sheet === "object" && !Array.isArray(source.sheet)
      ? (source.sheet as Record<string, unknown>)
      : null;
  if (!clientName || !criteria || !sheet) return null;

  const roleTitles = boundedStrings(criteria.role_titles, 20, 120);
  const workModes = boundedStrings(criteria.work_modes, 3, 20);
  const exclusions = boundedStrings(criteria.exclusions ?? [], 50, 120);
  const preferredTerms = boundedStrings(criteria.preferred_terms ?? [], 50, 120);
  const hasCountry = Object.hasOwn(criteria, "country");
  const hasCountries = Object.hasOwn(criteria, "countries");
  if (hasCountry === hasCountries) return null;
  const countries = onboardingCountryCodes(hasCountries ? criteria.countries : [criteria.country]);
  const freshnessHours = Number(criteria.freshness_hours);
  const dailyLimit = Number(source.daily_limit);
  const deliveryMode = clean(source.delivery_mode, 12).toLowerCase();
  const timezone = clean(source.timezone, 80);
  const sheetUrl = clean(sheet.url, 2048);
  const tab = clean(sheet.tab, 120);
  const mapping =
    sheet.column_mapping && typeof sheet.column_mapping === "object" && !Array.isArray(sheet.column_mapping)
      ? (sheet.column_mapping as Record<string, unknown>)
      : {};
  const columnMapping: Record<string, string> = {};
  for (const [field, header] of Object.entries(mapping)) {
    const cleanField = clean(field, 80);
    const cleanHeader = clean(header, 200);
    if (!cleanField || !cleanHeader || Object.keys(columnMapping).length >= 20) return null;
    columnMapping[cleanField] = cleanHeader;
  }

  if (
    !roleTitles?.length ||
    !workModes?.length ||
    !countries ||
    workModes.some((mode) => !["remote", "hybrid", "onsite"].includes(mode.toLowerCase())) ||
    !Number.isInteger(freshnessHours) ||
    freshnessHours < 1 ||
    freshnessHours > 72 ||
    !Number.isInteger(dailyLimit) ||
    dailyLimit < 1 ||
    dailyLimit > 2000 ||
    !["review", "auto"].includes(deliveryMode) ||
    !timezone ||
    !validTimeZone(timezone) ||
    !sheetUrl ||
    !tab ||
    exclusions === null ||
    preferredTerms === null
  ) {
    return null;
  }

  return {
    client_name: clientName,
    criteria: {
      role_titles: roleTitles,
      ...(hasCountries ? { countries } : { country: countries[0] }),
      work_modes: workModes.map((mode) => mode.toLowerCase()),
      exclusions,
      preferred_terms: preferredTerms,
      freshness_hours: freshnessHours,
    },
    daily_limit: dailyLimit,
    delivery_mode: deliveryMode,
    timezone,
    sheet: {
      url: sheetUrl,
      tab,
      column_mapping: columnMapping,
    },
  };
}

async function github(path: string, init?: RequestInit) {
  const secret = token();
  if (!secret) throw new Error("NOT_CONFIGURED");
  return fetch("https://api.github.com/repos/" + owner + "/" + repo + path, {
    ...init,
    headers: {
      Accept: "application/vnd.github+json",
      Authorization: "Bearer " + secret,
      "X-GitHub-Api-Version": "2022-11-28",
      "User-Agent": "JobSift-operator-onboarding",
      ...(init?.headers ?? {}),
    },
    cache: "no-store",
    signal: AbortSignal.timeout(10000),
  });
}


async function syncProvisioningKeyToGitHub() {
  const rawKey = provisioningKey();
  if (!validProvisioningKey(rawKey)) {
    throw new ProvisioningSyncError("PROVISIONING_KEY_INVALID");
  }

  let publicKeyResponse: Response;
  try {
    publicKeyResponse = await github("/actions/secrets/public-key");
  } catch {
    throw new ProvisioningSyncError("GITHUB_PUBLIC_KEY_REQUEST_FAILED");
  }
  if (!publicKeyResponse.ok) {
    throw new ProvisioningSyncError(
      "GITHUB_PUBLIC_KEY_REQUEST_FAILED",
      publicKeyResponse.status,
    );
  }

  let publicKey: { key?: string; key_id?: string };
  try {
    publicKey = (await publicKeyResponse.json()) as {
      key?: string;
      key_id?: string;
    };
  } catch {
    throw new ProvisioningSyncError("GITHUB_PUBLIC_KEY_RESPONSE_INVALID");
  }
  if (
    !publicKey ||
    typeof publicKey !== "object" ||
    typeof publicKey.key !== "string" ||
    !publicKey.key ||
    typeof publicKey.key_id !== "string" ||
    !publicKey.key_id
  ) {
    throw new ProvisioningSyncError("GITHUB_PUBLIC_KEY_RESPONSE_INVALID");
  }

  let encryptedValue: string;
  try {
    encryptedValue = await encryptGithubActionSecret(rawKey, publicKey.key);
  } catch (error) {
    if (error instanceof InvalidGithubActionsPublicKeyError) {
      throw new ProvisioningSyncError("GITHUB_PUBLIC_KEY_RESPONSE_INVALID");
    }
    throw new ProvisioningSyncError("GITHUB_SECRET_ENCRYPTION_FAILED");
  }

  let updateResponse: Response;
  try {
    updateResponse = await github("/actions/secrets/JOBSIFT_PROVISIONING_KEY", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        encrypted_value: encryptedValue,
        key_id: publicKey.key_id,
      }),
    });
  } catch {
    throw new ProvisioningSyncError("GITHUB_SECRET_WRITE_FAILED");
  }
  if (!updateResponse.ok) {
    throw new ProvisioningSyncError(
      "GITHUB_SECRET_WRITE_FAILED",
      updateResponse.status,
    );
  }
}

function publicResult(value: unknown, operation: string): Record<string, unknown> | null {
  if (!value || typeof value !== "object" || Array.isArray(value)) return null;
  const source = value as Record<string, unknown>;
  if (operation === "update_sheet") {
    if (!exactKeys(source, ["profile_id", "sheet_status", "binding_sha256", "changed"]) ||
        !exactString(source.profile_id, 16) || !/^[0-9a-f]{16}$/.test(source.profile_id) ||
        source.sheet_status !== "ready" || !exactString(source.binding_sha256, 64) ||
        !/^[0-9a-f]{64}$/.test(source.binding_sha256) || typeof source.changed !== "boolean") return null;
    return { profile_id: source.profile_id, sheet_status: "ready", binding_sha256: source.binding_sha256, changed: source.changed };
  }
  if (source.database_status === "connected" || source.google_auth_status === "authenticated") {
    return {
      database_status: clean(source.database_status, 32),
      google_auth_status: clean(source.google_auth_status, 32),
      checked_at: clean(source.checked_at, 64),
    };
  }
  if (Array.isArray(source.tabs)) {
    const tabs = source.tabs.filter((item): item is string => typeof item === "string").slice(0, 200);
    const headers = Array.isArray(source.headers)
      ? source.headers.filter((item): item is string => typeof item === "string").slice(0, 200)
      : [];
    const proposed =
      source.proposed_mapping && typeof source.proposed_mapping === "object"
        ? source.proposed_mapping
        : {};
    const missing = Array.isArray(source.missing_required_fields)
      ? source.missing_required_fields.filter((item): item is string => typeof item === "string")
      : [];
    return {
      tabs,
      selected_tab: clean(source.selected_tab, 120),
      headers,
      proposed_mapping: proposed,
      missing_required_fields: missing,
    };
  }
  return {
    client_name: clean(source.client_name, 120),
    destination_name: clean(source.destination_name, 120),
    delivery_mode: clean(source.delivery_mode, 20),
    daily_limit: Number.isInteger(source.daily_limit) ? source.daily_limit : null,
    sheet_status: clean(source.sheet_status, 32),
    brief_revision: Number.isInteger(source.brief_revision) ? source.brief_revision : null,
  };
}

function parseMarker(logs: string, marker: string) {
  const ansi = /\u001b\[[0-9;]*m/g;
  const line = logs
    .replace(ansi, "")
    .split("\n")
    .reverse()
    .find((candidate) => candidate.includes(marker));
  if (!line) return null;
  try {
    return JSON.parse(line.slice(line.indexOf(marker) + marker.length).trim()) as Record<string, unknown>;
  } catch {
    return null;
  }
}

function parseTextMarker(logs: string, marker: string) {
  const ansi = /\u001b\[[0-9;]*m/g;
  const line = logs
    .replace(ansi, "")
    .split("\n")
    .reverse()
    .find((candidate) => candidate.includes(marker));
  if (!line) return "";
  return line.slice(line.indexOf(marker) + marker.length).trim();
}

function exactSheetUpdateMarkers(logs: string, requestId: string, controlId: string) {
  // GitHub may prefix actual stdout with its UTC timestamp. Do not treat
  // rendered shell/Python source containing a marker string as a receipt.
  const markers = ["JOBSIFT_PROVISION_RESULT_CIPHERTEXT=", "JOBSIFT_PROVISION_ERROR=", "JOBSIFT_OPERATION_TRACE="];
  const found = new Map<string, string>();
  const ansi = /\u001b\[[0-9;]*m/g;
  for (const raw of logs.replace(ansi, "").split("\n")) {
    const line = raw.trim().replace(/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z[ \t]+/, "");
    const marker = markers.find((prefix) => line.startsWith(prefix));
    if (!marker) continue;
    if (found.has(marker)) throw new Error("Duplicate Sheet update receipt marker.");
    found.set(marker, line.slice(marker.length).trim());
  }
  const read = (prefix: string): Record<string, unknown> | null => {
    if (!found.has(prefix)) return null;
    const value = JSON.parse(found.get(prefix) ?? "") as Record<string, unknown>;
    if (!value || typeof value !== "object" || Array.isArray(value) ||
        value.operation !== "update_sheet" || value.request_id !== requestId || value.control_request_id !== controlId) {
      throw new Error("Conflicting Sheet update receipt identity.");
    }
    return value;
  };
  const ciphertext = found.get(markers[0]) ?? "";
  if (found.has(markers[0]) && !ciphertext) throw new Error("Empty Sheet update receipt.");
  const error = read(markers[1]);
  const trace = read(markers[2]);
  if ((ciphertext && error) || (!ciphertext && !error && !trace)) throw new Error("Unconfirmed Sheet update receipt.");
  return { ciphertext, error, trace };
}

export async function POST(request: NextRequest) {
  const controlRequestId = randomUUID();
  let requestId: string = randomUUID();
  let operation = "";

  const trace = (stage: string, details: Record<string, unknown> = {}) => {
    console.info("[JobSift onboarding] operation trace", {
      trace_id: controlRequestId,
      request_id: requestId,
      operation: operation || null,
      stage,
      ...details,
    });
  };
  const fail = (
    code: string,
    message: string,
    status: number,
    stage: string,
    httpStatus?: number,
  ) => {
    trace("failed", { code, stage, http_status: httpStatus ?? null });
    return response(
      {
        error: {
          code,
          message,
          stage,
          ...(httpStatus ? { http_status: httpStatus } : {}),
        },
        data: {
          state: "failed",
          operation: operation || null,
          request_id: requestId,
          control_request_id: controlRequestId,
        },
      },
      status,
      controlRequestId,
    );
  };

  const ownerDenied = ownerApiGuard(request);
  if (ownerDenied) {
    ownerDenied.headers.set("X-JobSift-Trace-Id", controlRequestId);
    return ownerDenied;
  }
  if (!validOwnerLoginOrigin(request)) {
    return fail(
      "FORBIDDEN",
      "Cross-origin onboarding requests are not allowed.",
      403,
      "request_validation",
    );
  }
  if (!request.headers.get("content-type")?.startsWith("application/json")) {
    return fail(
      "VALIDATION_ERROR",
      "Expected a JSON onboarding request.",
      400,
      "request_validation",
    );
  }

  let body: Record<string, unknown>;
  try {
    const parsed = await request.json();
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
      return fail(
        "VALIDATION_ERROR",
        "Invalid onboarding request.",
        400,
        "request_validation",
      );
    }
    body = parsed as Record<string, unknown>;
  } catch {
    return fail(
      "VALIDATION_ERROR",
      "Invalid onboarding request.",
      400,
      "request_validation",
    );
  }

  operation = clean(body.operation, 32);
  if (body.operation === "register_paused_client") {
    // This branch validates only a prepared immutable request. It cannot
    // share the legacy active-create dispatch even if that path is later
    // enabled. The real issuer/worker remains absent.
    if (!ownerAuthConfigured() || !isOwner(request)) return fail("OWNER_AUTH_REQUIRED",
      "Sign in as the owner to register a paused client.", 401, "request_validation");
    if (!exactKeys(body, ["operation", "preparation_witness", "headers", "payload"]) ||
        !body.payload || typeof body.payload !== "object" || Array.isArray(body.payload)) {
      return fail("VALIDATION_ERROR", "Invalid paused registration request.", 400, "request_validation");
    }
    const config = googleOwnerProofConfig(process.env, request.headers.get("origin") ?? "");
    if (!config) return fail("PREPARATION_WITNESS_HELD", "Sheet preparation could not be verified.", 503, "request_validation");
    try {
      const proof = verifyPreparationWitness(config, body.preparation_witness,
        request.cookies.get(OWNER_COOKIE)!.value);
      const candidate = body.payload as Record<string, unknown>;
      if (!exactKeys(candidate, ["request_id", "operation", "profile_status", "sheet_id", "header_sha256", "payload"]) ||
          candidate.request_id !== proof.registrationRequestId || candidate.operation !== "create_client" ||
          candidate.profile_status !== "paused" || candidate.sheet_id !== proof.sheetId ||
          candidate.header_sha256 !== proof.headerSha256 || preparationHeaderSha256(body.headers) !== proof.headerSha256) {
        throw new Error("unbound preparation");
      }
      const normalized = validatePayload("create_client", candidate.payload);
      // No silently trimmed/coerced values or ignored extra fields on this
      // new path. The normalized request is precisely what an admitted worker
      // can later seal for the same existing paused registration core.
      const canonical = (value: unknown): unknown => {
        if (Array.isArray(value)) return value.map(canonical);
        if (value && typeof value === "object") return Object.fromEntries(
          Object.entries(value).sort(([a], [b]) => a < b ? -1 : a > b ? 1 : 0)
            .map(([key, item]) => [key, canonical(item)]));
        return value;
      };
      if (!normalized || JSON.stringify(canonical(normalized)) !== JSON.stringify(canonical(candidate.payload)) ||
          normalized.client_name !== proof.clientName || normalized.delivery_mode !== "review") {
        throw new Error("unbound registration criteria");
      }
      const sheet = normalized.sheet as Record<string, unknown>;
      const target = parseSheetUrl(String(sheet.url));
      const mapping = sheet.column_mapping as Record<string, string>;
      const headers = body.headers as string[];
      if (target.fileId !== parseSheetUrl(proof.url).fileId ||
          (target.gid !== null && target.gid !== proof.sheetId) || sheet.tab !== proof.tab ||
          !["Job Title", "Company Name", "Job Link"].every(key => Object.hasOwn(mapping, key)) ||
          (proof.headerVersion === "v2" ? !exactV2DeliveryLayout(headers, mapping) :
            hasDeliveredOnHeader(headers) || Object.entries(mapping).some(([key, value]) =>
              !GOOGLE_DELIVERY_FIELDS.includes(key) || !headers.includes(value))) ||
          new Set(Object.values(mapping)).size !== Object.keys(mapping).length) {
        throw new Error("unbound worksheet");
      }
      requestId = proof.registrationRequestId;
      if (proof.existingRows !== 0) return fail("REGISTRATION_HISTORY_HELD",
        "Existing Sheet rows must be reconciled before registration.", 409, "request_validation");
    } catch {
      return fail("PREPARATION_WITNESS_HELD", "The prepared Sheet did not match this paused registration request.", 409, "request_validation");
    }
    return fail("PROVISIONING_ADMISSION_HELD",
      "Sheet preparation is verified. Client registration remains paused until protected database access is available.",
      503, "admission");
  }
  if (!allowedOperations.has(operation)) {
    return fail(
      "VALIDATION_ERROR",
      "Unsupported onboarding operation.",
      400,
      "request_validation",
    );
  }
  if (operation === "update_sheet") {
    if (!ownerAuthConfigured() || !isOwner(request)) return fail("OWNER_AUTH_REQUIRED", "Sign in as the owner to update a Sheet.", 401, "request_validation");
    if (!sheetUpdateEnabled()) return fail("SHEET_UPDATE_HELD", "Sheet updates are not enabled.", 503, "configuration");
  }
  const payload = validatePayload(operation, body.payload);
  if (!payload) {
    return fail(
      "VALIDATION_ERROR",
      "Some onboarding fields are missing or invalid.",
      400,
      "request_validation",
    );
  }

  // No trusted hosted transfer admission is currently installed for these
  // worker operations. Neither flags nor an authenticated browser request are
  // a durable per-operation reservation. Stop before credential reads, key
  // sync, encryption or dispatch; historical receipt GET remains available.
  if (!hostedProvisioningAdmissionAvailable()) {
    return fail("PROVISIONING_ADMISSION_HELD",
      "Client registration and backend health checks are paused until protected database access is available.",
      503, "admission");
  }

  if (!token()) {
    return fail(
      "CONTROL_NOT_CONFIGURED",
      "Production onboarding is not configured.",
      503,
      "configuration",
    );
  }
  if (!validProvisioningKey(provisioningKey())) {
    return fail(
      "PROVISIONING_NOT_CONFIGURED",
      "Secure client onboarding is not configured on this deployment.",
      503,
      "configuration",
    );
  }
  const serialized = JSON.stringify(operation === "update_sheet"
    ? { request_id: requestId, control_request_id: controlRequestId, operation, payload }
    : payload);
  if (Buffer.byteLength(serialized, "utf8") > 20_000) {
    return fail(
      "VALIDATION_ERROR",
      "Onboarding request is too large.",
      400,
      "request_validation",
    );
  }
  const ciphertext = encryptProvisioningPayload(provisioningKey(), serialized);
  if (!ciphertext) {
    return fail(
      "PROVISIONING_NOT_CONFIGURED",
      "Secure client onboarding is not configured on this deployment.",
      503,
      "payload_encryption",
    );
  }

  // A health check verifies already-configured credentials; it never creates or rotates one.
  if (operation !== "health_check" && operation !== "update_sheet") {
    trace("secret_sync_started");
    try {
      await syncProvisioningKeyToGitHub();
    } catch (error) {
      const failure = describeProvisioningSyncFailure(error);
      trace("secret_sync_failed", {
        code: failure.code,
        stage: failure.stage,
        http_status: failure.httpStatus ?? null,
      });
      return response(
        {
          error: {
            code: failure.code,
            message: failure.message,
            stage: failure.stage,
            ...(failure.httpStatus ? { http_status: failure.httpStatus } : {}),
          },
          data: {
            state: "failed",
            operation,
            request_id: requestId,
            control_request_id: controlRequestId,
          },
        },
        503,
        controlRequestId,
      );
    }
  }

  const selectedWorkflow = operation === "health_check" ? healthWorkflow : workflow;
  let dispatched: Response;
  trace("workflow_dispatch_started", { workflow: selectedWorkflow });
  try {
    dispatched = await github("/actions/workflows/" + selectedWorkflow + "/dispatches", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        ref: "main",
        inputs: {
          request_id: requestId,
          operation,
          payload_ciphertext: ciphertext,
          control_request_id: controlRequestId,
        },
      }),
    });
  } catch {
    return fail(
      "ONBOARDING_DISPATCH_REQUEST_FAILED",
      "JobSift could not reach GitHub to start this action.",
      502,
      "workflow_dispatch",
    );
  }

  if (dispatched.status !== 204) {
    return fail(
      "ONBOARDING_DISPATCH_FAILED",
      "GitHub rejected the request to start this action.",
      502,
      "workflow_dispatch",
      dispatched.status,
    );
  }

  trace("workflow_dispatch_accepted");
  return response(
    {
      data: {
        state: "queued",
        operation,
        request_id: requestId,
        control_request_id: controlRequestId,
      },
    },
    202,
    controlRequestId,
  );
}

export async function GET(request: NextRequest) {
  const controlRequestId =
    request.nextUrl.searchParams.get("control_request_id")?.trim().toLowerCase() ?? "";
  const traceId = validRequestId(controlRequestId) ? controlRequestId : randomUUID();
  const requestedIds = request.nextUrl.searchParams.getAll("request_id");
  const expectedRequestId = requestedIds[0] ?? "";
  const ownerDenied = ownerApiGuard(request);
  if (ownerDenied) {
    ownerDenied.headers.set("X-JobSift-Trace-Id", traceId);
    return ownerDenied;
  }
  if (!validRequestId(controlRequestId)) {
    return invalid("A valid onboarding request is required.", traceId);
  }
  if (requestedIds.length) {
    if (requestedIds.length !== 1 || request.nextUrl.searchParams.getAll("control_request_id").length !== 1 ||
        !validRequestId(expectedRequestId)) return invalid("A valid request reference is required.", traceId);
    if (!ownerAuthConfigured() || !isOwner(request)) return response({ error: {
      code: "OWNER_AUTH_REQUIRED", message: "Sign in as the owner to read this request.",
    } }, 401, traceId);
  }
  if (!token()) {
    return response(
      { error: { code: "CONTROL_NOT_CONFIGURED", message: "Production onboarding is not configured." } },
      503,
      traceId,
    );
  }
  if (!validProvisioningKey(provisioningKey())) {
    return response(
      {
        error: {
          code: "PROVISIONING_NOT_CONFIGURED",
          message: "Secure client onboarding is not configured on this deployment.",
        },
      },
      503,
      traceId,
    );
  }

  let stage = "workflow_lookup";
  let runId: number | null = null;
  let healthTimeout: ((workerRequestId?: string) => NextResponse) | undefined;
  try {
    const runsResponse = await github(
      "/actions/runs?event=workflow_dispatch&per_page=100",
    );
    if (!runsResponse.ok) {
      throw new Error("GitHub workflow lookup failed with HTTP " + runsResponse.status);
    }
    const runsBody = (await runsResponse.json()) as { workflow_runs?: GithubRun[] };
    const matchingRuns = (runsBody.workflow_runs ?? []).filter(
      (item) =>
        item.display_title === titlePrefix + controlRequestId ||
        item.display_title === healthTitlePrefix + controlRequestId,
    );
    const run = matchingRuns[0];
    if (!run) {
      return response(
        {
          data: {
            state: "queued",
            control_request_id: controlRequestId,
            workflow_run_id: null,
          },
        },
        200,
        controlRequestId,
      );
    }
    if (expectedRequestId && (matchingRuns.length !== 1 || run.display_title !== titlePrefix + controlRequestId ||
        run.event !== "workflow_dispatch" || run.head_branch !== "main" || run.run_attempt !== 1 ||
        !Number.isSafeInteger(run.id) || run.id <= 0)) {
      throw new Error("Sheet update run identity was not unique and exact.");
    }
    runId = run.id;

    const runMeta = {
      workflow_run_id: run.id,
      workflow_run_url: clean(run.html_url, 500),
      run_number: Number.isInteger(run.run_number) ? run.run_number : null,
      created_at: clean(run.created_at, 64),
      updated_at: clean(run.updated_at, 64),
      completed_at: clean(run.completed_at, 64),
    };

    if (run.status !== "completed") {
      return response(
        {
          data: {
            state: run.status || "in_progress",
            control_request_id: controlRequestId,
            ...runMeta,
          },
        },
        200,
        controlRequestId,
      );
    }

    if (
      run.display_title === healthTitlePrefix + controlRequestId &&
      run.conclusion === "timed_out" && Number.isSafeInteger(run.id) && run.id > 0
    ) {
      // Actions can time out before the worker emits anything. Do not apply
      // this fallback to provisioning: a mutation may already have committed.
      healthTimeout = (workerRequestId) => response({
        data: {
          state: "failed",
          operation: "health_check",
          code: "HEALTH_WORKFLOW_TIMED_OUT",
          stage: "workflow_timeout",
          message: "The backend check timed out before health could be verified.",
          request_id: workerRequestId ?? null,
          control_request_id: controlRequestId,
          conclusion: "timed_out",
          ...runMeta,
        },
      }, 200, controlRequestId);
    }

    stage = "job_lookup";
    const jobsResponse = await github("/actions/runs/" + run.id + "/jobs?per_page=100");
    if (!jobsResponse.ok) {
      throw new Error("GitHub workflow job lookup failed with HTTP " + jobsResponse.status);
    }
    const jobsBody = (await jobsResponse.json()) as {
      jobs?: Array<{ id: number; name: string }>;
    };
    const job = (jobsBody.jobs ?? []).find((item) => item.name === "provision");
    if (!job) throw new Error("Provisioning job was not found.");

    stage = "workflow_logs";
    const logsResponse = await github("/actions/jobs/" + job.id + "/logs");
    if (!logsResponse.ok) {
      throw new Error("GitHub workflow logs could not be read (HTTP " + logsResponse.status + ").");
    }
    const logs = await logsResponse.text();

    stage = "result_decryption";
    const strictMarkers = expectedRequestId ? exactSheetUpdateMarkers(logs, expectedRequestId, controlRequestId) : null;
    const ciphertext = strictMarkers ? strictMarkers.ciphertext : parseTextMarker(logs, "JOBSIFT_PROVISION_RESULT_CIPHERTEXT=");
    if (ciphertext) {
      const plaintext = decryptProvisioningPayload(provisioningKey(), ciphertext);
      if (!plaintext) throw new Error("The encrypted operation result could not be verified.");
      const marker = JSON.parse(plaintext) as Record<string, unknown>;
      const resultRequestId = clean(marker.request_id, 36);
      const resultControlId = clean(marker.control_request_id, 36);
      const operation = clean(marker.operation, 32);
      if (
        !validRequestId(resultRequestId) ||
        resultControlId !== controlRequestId ||
        !allowedOperations.has(operation)
      ) {
        throw new Error("The operation result did not match its request reference.");
      }
      if (expectedRequestId && (!exactKeys(marker, ["request_id", "control_request_id", "operation", "result"]) ||
          marker.operation !== "update_sheet" || marker.request_id !== expectedRequestId || marker.control_request_id !== controlRequestId)) {
        throw new Error("Sheet update receipt does not match the exact requested operation.");
      }
      if (operation === "update_sheet" && (!ownerAuthConfigured() || !isOwner(request) ||
          !validRequestId(expectedRequestId) || resultRequestId !== expectedRequestId || matchingRuns.length !== 1 ||
          run.display_title !== titlePrefix + controlRequestId || run.event !== "workflow_dispatch" ||
          run.head_branch !== "main" || run.run_attempt !== 1)) {
        throw new Error("Sheet update receipt did not match its signed request.");
      }
      const result = publicResult(marker.result, operation);
      if (!result) throw new Error("The operation result was invalid.");
      const workflowWarning =
        run.conclusion === "success" ? null : "post_operation_workflow_step_failed";
      console.info("[JobSift onboarding] operation completed", {
        trace_id: controlRequestId,
        request_id: resultRequestId,
        operation,
        workflow_run_id: run.id,
        conclusion: run.conclusion,
        workflow_warning: workflowWarning,
      });
      return response(
        {
          data: {
            state: "ready",
            operation,
            request_id: resultRequestId,
            control_request_id: controlRequestId,
            result,
            workflow_conclusion: run.conclusion,
            workflow_warning: workflowWarning,
            ...runMeta,
          },
        },
        200,
        controlRequestId,
      );
    }
    if (run.conclusion === "success") {
      throw new Error("The successful workflow did not emit an operation result.");
    }

    stage = "worker_failure";
    const error = strictMarkers ? strictMarkers.error : parseMarker(logs, "JOBSIFT_PROVISION_ERROR=");
    const workflowTrace = strictMarkers ? strictMarkers.trace : parseMarker(logs, "JOBSIFT_OPERATION_TRACE=");
    const errorControlId = clean(error?.control_request_id, 36);
    const traceControlId = clean(workflowTrace?.control_request_id, 36);
    if (
      (errorControlId && errorControlId !== controlRequestId) ||
      (traceControlId && traceControlId !== controlRequestId)
    ) {
      throw new Error("The worker failure did not match its request reference.");
    }
    const errorRequestId = clean(error?.request_id, 36);
    const traceRequestId = clean(workflowTrace?.request_id, 36);
    const operation = clean(error?.operation, 32) || clean(workflowTrace?.operation, 32);
    if (expectedRequestId && operation !== "update_sheet") throw new Error("Unconfirmed Sheet update failure identity.");
    if (operation === "update_sheet" && (!ownerAuthConfigured() || !isOwner(request) ||
        !validRequestId(expectedRequestId) || (errorRequestId || traceRequestId) !== expectedRequestId ||
        matchingRuns.length !== 1 || run.display_title !== titlePrefix + controlRequestId ||
        run.event !== "workflow_dispatch" || run.head_branch !== "main" || run.run_attempt !== 1)) {
      throw new Error("Sheet update failure did not match its signed request.");
    }
    const failedStage = clean(workflowTrace?.failed_stage, 64);
    if (healthTimeout && !error && !failedStage) {
      return healthTimeout(
        traceControlId === controlRequestId && validRequestId(traceRequestId)
          ? traceRequestId
          : undefined,
      );
    }
    const failureStage = operation === "update_sheet"
      ? (error ? "worker_execution" : "workflow_setup")
      : error
      ? "worker_execution"
      : failedStage
        ? "workflow_setup:" + failedStage
        : "worker_execution";
    let code =
      clean(error?.code, 80) ||
      (failedStage ? "WORKFLOW_SETUP_FAILED" : "PROVISIONING_FAILED");
    let message =
      clean(error?.message, 500) ||
      (failedStage
        ? "GitHub Actions failed during " + failedStage.replace(/_/g, " ") + " before the worker returned a result."
        : "JobSift could not complete this action. Check the connection and try again.");
    if (operation === "update_sheet") {
      const messages: Record<string, string> = {
        SHEET_UPDATE_HELD: "Sheet updates are not enabled.",
        SHEET_UPDATE_ADMISSION_HELD: "Sheet update transfer admission is held.",
        REQUEST_ENVELOPE_MISMATCH: "The encrypted Sheet request did not match its reference.",
        SHEET_BINDING_CHANGED: "The Sheet registration changed. Refresh it before saving.",
        REQUEST_STATE_CHANGED: "The Sheet request changed. Check its status before retrying.",
        REVIEW_DESTINATION_BOUND: "Resolve the associated Review tab before changing workbooks.",
      };
      if (!Object.hasOwn(messages, code)) code = "SHEET_UPDATE_UNCONFIRMED";
      message = messages[code] ?? "The Sheet update could not be confirmed. Check its status before retrying.";
    }
    const failedRequestId = validRequestId(errorRequestId)
      ? errorRequestId
      : traceRequestId;
    console.error("[JobSift onboarding] operation failed", {
      trace_id: controlRequestId,
      request_id: validRequestId(failedRequestId) ? failedRequestId : null,
      operation: allowedOperations.has(operation) ? operation : null,
      workflow_run_id: run.id,
      code,
      stage: failureStage,
    });
    return response(
      {
        data: {
          state: "failed",
          code,
          stage: failureStage,
          message,
          operation: allowedOperations.has(operation) ? operation : null,
          request_id: validRequestId(failedRequestId) ? failedRequestId : null,
          control_request_id: controlRequestId,
          conclusion: run.conclusion,
          ...runMeta,
        },
      },
      200,
      controlRequestId,
    );
  } catch {
    if (healthTimeout && (stage === "job_lookup" || stage === "workflow_logs")) {
      return healthTimeout();
    }
    console.error("[JobSift onboarding] status lookup failed", {
      trace_id: controlRequestId,
      workflow_run_id: runId,
      stage,
    });
    return response(
      {
        error: {
          code: "ONBOARDING_STATUS_FAILED",
          message: "JobSift could not verify this action's status. Use the request reference when checking logs.",
          stage,
        },
        data: {
          state: "unknown",
          control_request_id: controlRequestId,
          workflow_run_id: runId,
        },
      },
      502,
      controlRequestId,
    );
  }
}
