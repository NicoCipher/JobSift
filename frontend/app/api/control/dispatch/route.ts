import { randomUUID } from "node:crypto";
import { isOwner, ownerApiGuard, ownerAuthConfigured, validOwnerLoginOrigin } from "../../../../lib/owner-auth";
import { NextRequest, NextResponse } from "next/server";
import { canonicalTimeZone, validBatchId, validGenerationId, validRemovedOrdinals } from "../../../../lib/control-validation";
import { verifyOperatorCapability, operatorCapabilityKey } from "../../../../lib/operator-capability";
import { standingSourceDispatchAdmission } from "../../../../lib/standing-source-server";
import { configuredOperatorProfilesRaw, isOperatorProfileAllowed } from "../../../../lib/operator-profiles";

export const dynamic = "force-dynamic";

const owner = "NicoCipher";
const repo = "JobSift";
const inventoryWorkflow = "refresh-live-inventory.yml";
const deliveryWorkflow = "client-delivery-control.yml";

const workdayTargets = new Set(["1", "5", "10", "20", "25"]);
const workdayConcurrency = new Set(["4", "6", "8"]);
const yieldExtraBudgets = new Set(["0", "25", "50", "75", "100"]);
const deliveryOperations = new Set([
  "list",
  "status",
  "pause",
  "resume",
  "sheet-check",
  "sheet-disable",
  "sheet-enable",
  "set-quota",
  "set-mode",
  "set-timezone",
  "run-now",
  "release-batch",
  "release-selection",
  "discard-batch",
]);

function clean(value: unknown, max = 160): string {
  return typeof value === "string" ? value.trim().slice(0, max) : "";
}

function invalid(message: string) {
  return NextResponse.json(
    { error: { code: "VALIDATION_ERROR", message } },
    { status: 400, headers: { "Cache-Control": "no-store" } },
  );
}

function githubToken() {
  return process.env.JOBSIFT_GITHUB_TOKEN?.trim() ?? "";
}

function controlUnavailable() {
  return NextResponse.json(
    {
      error: {
        code: "CONTROL_NOT_CONFIGURED",
        message: "Production controls are not configured on this deployment.",
      },
    },
    { status: 503, headers: { "Cache-Control": "no-store" } },
  );
}

async function setWorkflowState(enabled: boolean) {
  const token = githubToken();
  if (!token) return controlUnavailable();
  const action = enabled ? "enable" : "disable";
  const response = await fetch(
    `https://api.github.com/repos/${owner}/${repo}/actions/workflows/${encodeURIComponent(inventoryWorkflow)}/${action}`,
    {
      method: "PUT",
      headers: {
        Accept: "application/vnd.github+json",
        Authorization: `Bearer ${token}`,
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "JobSift-operator-control",
      },
      cache: "no-store",
      signal: AbortSignal.timeout(10000),
    },
  );
  if (response.status !== 204) {
    return NextResponse.json(
      {
        error: {
          code: "CONTROL_DISPATCH_FAILED",
          message: `GitHub did not ${action} the inventory workflow.`,
        },
      },
      { status: 502, headers: { "Cache-Control": "no-store" } },
    );
  }
  return NextResponse.json(
    { data: { accepted: true, action } },
    { status: 202, headers: { "Cache-Control": "no-store" } },
  );
}

function dispatchError(controlRequestId: string, uncertain: boolean, status: number) {
  return NextResponse.json(
    {
      error: {
        code: uncertain ? "CONTROL_DISPATCH_UNCONFIRMED" : "CONTROL_DISPATCH_FAILED",
        message: uncertain
          ? "JobSift could not confirm whether the command was accepted. Check status before trying again."
          : "GitHub did not accept the JobSift command.",
        stage: "workflow_dispatch",
        control_request_id: controlRequestId,
        retryable: false,
      },
    },
    { status, headers: { "Cache-Control": "no-store", "X-Request-ID": controlRequestId } },
  );
}

const CONTROL_REQUEST_ID = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;

async function dispatch(workflow: string, inputs: Record<string, string>, requestedId?: unknown) {
  const token = githubToken();
  if (!token) return controlUnavailable();
  if (requestedId !== undefined &&
      (typeof requestedId !== "string" || !CONTROL_REQUEST_ID.test(requestedId))) {
    return invalid("Invalid control request correlation ID.");
  }
  const controlRequestId = typeof requestedId === "string" ? requestedId.toLowerCase() : randomUUID();
  let response: Response;
  try {
    response = await fetch(
      `https://api.github.com/repos/${owner}/${repo}/actions/workflows/${encodeURIComponent(workflow)}/dispatches`,
      {
        method: "POST",
        headers: {
          Accept: "application/vnd.github+json",
          Authorization: `Bearer ${token}`,
          "Content-Type": "application/json",
          "X-GitHub-Api-Version": "2022-11-28",
          "User-Agent": "JobSift-operator-control",
        },
        body: JSON.stringify({
          ref: "main",
          inputs: { ...inputs, control_request_id: controlRequestId },
        }),
        cache: "no-store",
        signal: AbortSignal.timeout(10000),
      },
    );
  } catch (error) {
    // A transport failure may happen AFTER GitHub received the dispatch. Never
    // repeat it or claim rejection: the original request ID still identifies it.
    return dispatchError(controlRequestId, true,
      error instanceof Error && error.name === "TimeoutError" ? 504 : 502);
  }
  if (response.status !== 204) {
    // A definitive 4xx rejection is different from a timeout, gateway failure,
    // or undocumented response. Do not turn ambiguous acceptance into a retry.
    const uncertain = response.status < 400 || response.status >= 500 || response.status === 408;
    return dispatchError(controlRequestId, uncertain, 502);
  }
  return NextResponse.json(
    { data: { accepted: true, workflow, control_request_id: controlRequestId } },
    { status: 202, headers: { "Cache-Control": "no-store", "X-Request-ID": controlRequestId } },
  );
}

export async function POST(request: NextRequest) {
  const ownerDenied = ownerApiGuard(request);
  if (ownerDenied) return ownerDenied;
  if (!validOwnerLoginOrigin(request)) {
    return NextResponse.json(
      { error: { code: "FORBIDDEN", message: "Cross-origin control requests are not allowed." } },
      { status: 403, headers: { "Cache-Control": "no-store" } },
    );
  }
  if (!request.headers.get("content-type")?.startsWith("application/json")) {
    return invalid("Expected a JSON control request.");
  }

  let body: Record<string, unknown>;
  try {
    body = (await request.json()) as Record<string, unknown>;
  } catch {
    return invalid("Invalid JSON control request.");
  }

  const command = clean(body.command, 40);
  // Explicit source-only intent may never fall back to an uncounted inventory
  // job. It is independent of client display/control state and is freshly
  // admitted via actual GitHub runtime metadata before dispatch.
  if (command === "source-now") {
    if (!ownerAuthConfigured() || !isOwner(request)) return NextResponse.json({ error: { code: "FORBIDDEN",
      message: "A verified owner session is required for standing sourcing." } }, { status: 403, headers: { "Cache-Control": "no-store" } });
    const admission=await standingSourceDispatchAdmission(githubToken());
    if (admission==="existing") return NextResponse.json({ error: { code: "SOURCE_HOUR_ALREADY_STARTED",
      message: "A source run already exists this hour. Check its activity; no new search was requested." } },
      { status: 409, headers: { "Cache-Control": "no-store" } });
    if (admission!=="ready") {
      return NextResponse.json({ error: { code: "SOURCE_ADMISSION_HELD",
        message: "Standing sourcing is not ready. No search was requested." } },
        { status: 503, headers: { "Cache-Control": "no-store" } });
    }
    return dispatch(inventoryWorkflow, { standing_source_only: "true" }, body.control_request_id);
  }
  if (process.env.JOBSIFT_CANONICAL_PROFILE_DISPLAY_PIN?.trim()) {
    return NextResponse.json({ error: { code: "CONTROL_ADMISSION_HELD",
      message: "Read-only canonical client display is active. Live controls stay locked." } },
      { status: 503, headers: { "Cache-Control": "no-store" } });
  }

  if (command === "inventory-schedule-pause") return setWorkflowState(false);
  if (command === "inventory-schedule-resume") return setWorkflowState(true);

  if (command === "inventory-refresh") {
    const targets = clean(body.workday_targets, 4);
    const concurrency = clean(body.workday_detail_concurrency, 2);
    const yieldExtraBudget = clean(body.yield_extra_budget, 3) || "100";
    if (!workdayTargets.has(targets) || !workdayConcurrency.has(concurrency)) {
      return invalid("Unsupported guarded Workday settings.");
    }
    if (!yieldExtraBudgets.has(yieldExtraBudget)) {
      return invalid("Yield-aware bonus budget must be 0, 25, 50, 75, or 100.");
    }
    return dispatch(inventoryWorkflow, {
      workday_targets: targets,
      workday_detail_concurrency: concurrency,
      yield_extra_budget: yieldExtraBudget,
    }, body.control_request_id);
  }

  if (command === "client-control") {
    const operation = clean(body.operation, 24);
    if (!deliveryOperations.has(operation)) return invalid("Unsupported client control operation.");

    const profileId = clean(body.profile_id, 64);
    const batchId = clean(body.batch_id, 160);
    const quota = clean(body.daily_quota, 8);
    const mode = clean(body.delivery_mode, 16);
    const timezone = clean(body.timezone, 80);
    const removedOrdinals = clean(body.removed_ordinals, 30000);
    const expectedGenerationId = clean(body.expected_generation_id, 80);
    const profileCapability = clean(body.profile_capability, 240);

    if (!["list"].includes(operation) && !/^[0-9a-f]{16}$/.test(profileId)) {
      return invalid("A valid opaque delivery profile ID is required.");
    }
    if (
      operation !== "list" &&
      !isOperatorProfileAllowed(
        configuredOperatorProfilesRaw(),
        profileId,
      ) &&
      !verifyOperatorCapability(
        operatorCapabilityKey(),
        profileId,
        profileCapability,
      )
    ) {
      return NextResponse.json(
        {
          error: {
            code: "FORBIDDEN",
            message: "This client is not in the operator control catalogue.",
          },
        },
        { status: 403, headers: { "Cache-Control": "no-store" } },
      );
    }
    if (operation === "set-quota") {
      const parsed = Number(quota);
      if (!Number.isInteger(parsed) || parsed < 1 || parsed > 2000) {
        return invalid("Daily quota must be an integer from 1 to 2000.");
      }
    }
    if (operation === "set-mode" && !["review", "auto"].includes(mode)) {
      return invalid("Delivery mode must be review or auto.");
    }
    const canonicalTimezone =
      operation === "set-timezone" ? canonicalTimeZone(timezone) : "Africa/Lagos";
    if (operation === "set-timezone" && !canonicalTimezone) {
      return invalid("Timezone must be a valid IANA timezone.");
    }
    if (
      ["release-batch", "release-selection", "discard-batch"].includes(operation) &&
      !validBatchId(batchId)
    ) {
      return invalid("Batch ID must be a valid JobSift batch UUID.");
    }
    if (
      operation === "release-selection" &&
      !validRemovedOrdinals(removedOrdinals)
    ) {
      return invalid("Removed review rows must be comma-separated positive integers.");
    }
    if (
      operation === "release-selection" &&
      !validGenerationId(expectedGenerationId)
    ) {
      return invalid("Reviewed batch revision is missing or invalid. Reload the review.");
    }

    return dispatch(deliveryWorkflow, {
      operation,
      profile_id: profileId,
      daily_quota: quota || "100",
      delivery_mode: mode || "review",
      timezone: canonicalTimezone ?? "Africa/Lagos",
      batch_id: batchId,
      removed_ordinals: removedOrdinals,
      expected_generation_id: expectedGenerationId,
    }, body.control_request_id);
  }

  return invalid("Unsupported JobSift control command.");
}
