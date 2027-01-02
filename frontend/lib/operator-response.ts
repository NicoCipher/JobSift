import { readUnconfirmedDispatch, rememberUnconfirmedDispatch, rejectUnconfirmedDispatch } from "./unconfirmed-control";

export type OperatorResponseBody = {
  data?: unknown;
  error?: {
    message?: unknown;
    code?: unknown;
  };
};

function statusExplanation(status: number, fallback: string) {
  if (status === 401) return "Your owner session has expired. Sign in again before retrying.";
  if (status === 403) return "This action was denied. Check your owner access and connection.";
  if (status === 408 || status === 504) return "JobSift timed out. Check the latest state before trying again.";
  if (status === 429) return "JobSift has reached a request limit. Wait before checking again.";
  if (status >= 500) return "JobSift is temporarily unavailable. Your latest delivery state is not confirmed.";
  return fallback;
}

/**
 * API responses cannot be assumed to be JSON: auth proxies, unavailable
 * backends and upstream errors sometimes return HTML. Never imply a
 * command succeeded when a reply is unreadable.
 */
export async function readOperatorJson(
  response: Response,
  fallback = "JobSift couldn't complete the request.",
): Promise<OperatorResponseBody> {
  let body: OperatorResponseBody;
  try {
    body = (await response.json()) as OperatorResponseBody;
  } catch {
    throw new Error(
      response.ok
        ? "JobSift's reply could not be verified. Check current status before repeating an action."
        : statusExplanation(response.status, fallback),
    );
  }
  if (!body || typeof body !== "object" || Array.isArray(body)) {
    throw new Error("JobSift returned an unexpected reply. Check current status before retrying.");
  }
  if (!response.ok) {
    const message = body.error?.message;
    throw new Error(
      typeof message === "string" && message.trim()
        ? message
        : statusExplanation(response.status, fallback),
    );
  }
  return body;
}


export class ControlDispatchUnconfirmed extends Error {
  readonly controlRequestId: string | null;

  constructor(controlRequestId: string | null = null) {
    super(controlRequestId
      ? "JobSift could not confirm whether the command was accepted. Checking its original request; do not repeat it."
      : "JobSift could not confirm whether the command was accepted. Check recorded activity before repeating it.");
    this.name = "ControlDispatchUnconfirmed";
    this.controlRequestId = controlRequestId;
  }
}

/** Submit one worker command. A failed response is not evidence that it wasn't accepted. */
export async function sendWorkflowCommand(payload: Record<string, string>) {
  const unresolved = readUnconfirmedDispatch();
  if (unresolved) throw new ControlDispatchUnconfirmed(unresolved);

  // Generate the workflow's correlation before the POST so a lost browser
  // response is recoverable too. UUID identifies evidence; it is not a
  // server-side idempotency key and must never be used for an automatic retry.
  if (typeof globalThis.crypto?.randomUUID !== "function") {
    throw new Error("JobSift could not create a request reference. No command was sent.");
  }
  const requestId = globalThis.crypto.randomUUID();
  if (!rememberUnconfirmedDispatch(requestId)) {
    throw new Error("JobSift could not save the request reference in this browser. No command was sent.");
  }

  let response: Response;
  try {
    response = await fetch("/api/control/dispatch", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ...payload, control_request_id: requestId }),
    });
  } catch {
    throw new ControlDispatchUnconfirmed(requestId);
  }
  if (response.ok) {
    try {
      if (response.status !== 202) throw new ControlDispatchUnconfirmed(requestId);
      const body = await readOperatorJson(response, "JobSift control request failed.");
      const data = body.data as { accepted?: unknown; control_request_id?: unknown } | undefined;
      if (!data || data.accepted !== true || data.control_request_id !== requestId) {
        throw new ControlDispatchUnconfirmed(requestId);
      }
      return body;
    } catch {
      throw new ControlDispatchUnconfirmed(requestId);
    }
  }

  let error: { code?: unknown; stage?: unknown; control_request_id?: unknown } | undefined;
  try {
    error = (await response.clone().json())?.error;
  } catch {
    // A generic proxy error cannot tell us whether GitHub accepted the command.
  }
  const code = error?.code;
  if (code === "CONTROL_DISPATCH_UNCONFIRMED") {
    // Preserve the original ID even if an unexpected reply claims another ID.
    throw new ControlDispatchUnconfirmed(requestId);
  }
  // Match the explicit errors that the authenticated dispatch handler
  // returns before sending a worker command, or its exact verified upstream
  // rejection. An untyped proxy reply (including 401/403/429) isn't proof.
  const knownRejection =
    (response.status === 400 && code === "VALIDATION_ERROR") ||
    (response.status === 409 && code === "SOURCE_HOUR_ALREADY_STARTED") ||
    (response.status === 401 && code === "OWNER_AUTH_REQUIRED") ||
    (response.status === 403 && code === "FORBIDDEN") ||
    (response.status === 503 && (code === "CONTROL_NOT_CONFIGURED" || code === "OWNER_AUTH_NOT_CONFIGURED" || code === "SOURCE_ADMISSION_HELD" || code === "CONTROL_ADMISSION_HELD")) ||
    (response.status === 502 && code === "CONTROL_DISPATCH_FAILED" &&
      error?.stage === "workflow_dispatch" && error.control_request_id === requestId);
  if (!knownRejection) throw new ControlDispatchUnconfirmed(requestId);
  rejectUnconfirmedDispatch(requestId);
  return readOperatorJson(response, "JobSift control request failed.");
}


const TRACE_REQUEST_ID = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;

const TRACE_MESSAGES = {
  INVENTORY_PLAN_FAILED: "Inventory planning failed. Collection and delivery did not start.",
  INVENTORY_NO_WORK: "No inventory work was required. Collection and delivery did not start.",
  DELIVERY_CONTROL_SETUP_FAILED: "Delivery setup failed before the control action started.",
  DELIVERY_CONTROL_FAILED: "The delivery control action failed. Its effects may be uncertain.",
  CONTROL_RESULT_UNCONFIRMED: "The workflow ended, but JobSift could not verify the terminal worker result.",
  CONTROL_RESULT_VERIFIED: "The workflow reported its correlated state result.",
} as const;

export type ControlTrace = {
  control_request_id: string;
  run_id: number;
  run_attempt: number;
  run_number: number;
  url: string;
  status: string;
  conclusion: string | null;
  code?: keyof typeof TRACE_MESSAGES;
  stage?: string;
  no_effect?: boolean;
};

export function readControlTrace(value: unknown): ControlTrace | null {
  if (!value || typeof value !== "object") return null;
  const trace = value as Partial<ControlTrace>;
  if (typeof trace.control_request_id !== "string" || !TRACE_REQUEST_ID.test(trace.control_request_id)
      || typeof trace.run_id !== "number" || !Number.isSafeInteger(trace.run_id) || trace.run_id < 1
      || typeof trace.run_attempt !== "number" || !Number.isSafeInteger(trace.run_attempt) || trace.run_attempt < 1
      || typeof trace.run_number !== "number" || !Number.isSafeInteger(trace.run_number) || trace.run_number < 1
      || trace.url !== `https://github.com/NicoCipher/JobSift/actions/runs/${trace.run_id}/attempts/${trace.run_attempt}`
      || typeof trace.status !== "string" || !["queued", "waiting", "pending", "in_progress", "requested", "completed"].includes(trace.status)
      || !(trace.conclusion === null || typeof trace.conclusion === "string")
      || (trace.code !== undefined && !Object.hasOwn(TRACE_MESSAGES, trace.code))) return null;
  return trace as ControlTrace;
}

/** A terminal workflow is not a verified mutation result. Release only an
 * exactly correlated, attempt-specific, proven pre-action/no-work result. */
export function noEffectControlResult(value: unknown, requestId: string | null) {
  const trace = readControlTrace(value);
  if (!trace || !requestId || trace.control_request_id !== requestId || trace.status !== "completed"
      || trace.no_effect !== true) return null;
  const failed = ["failure", "timed_out", "cancelled"].includes(trace.conclusion ?? "");
  const noWork = trace.code === "INVENTORY_NO_WORK" && trace.stage === "inventory_plan" && trace.conclusion === "success";
  const beforeAction = failed && (
    (trace.code === "INVENTORY_PLAN_FAILED" && trace.stage === "inventory_plan")
    || (trace.code === "DELIVERY_CONTROL_SETUP_FAILED" && trace.stage === "worker_setup")
  );
  if (!noWork && !beforeAction) return null;
  return { trace, message: TRACE_MESSAGES[trace.code!], tone: noWork ? "success" as const : "error" as const };
}

export function controlTraceMessage(trace: ControlTrace): string {
  if (trace.code === "INVENTORY_PLAN_FAILED" && trace.no_effect !== true) {
    return "Inventory planning failed. Whether later work started remains unverified.";
  }
  return trace.code ? TRACE_MESSAGES[trace.code] : "The exact workflow is still running.";
}
