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
    (response.status === 401 && code === "OWNER_AUTH_REQUIRED") ||
    (response.status === 403 && code === "FORBIDDEN") ||
    (response.status === 503 && (code === "CONTROL_NOT_CONFIGURED" || code === "OWNER_AUTH_NOT_CONFIGURED")) ||
    (response.status === 502 && code === "CONTROL_DISPATCH_FAILED" &&
      error?.stage === "workflow_dispatch" && error.control_request_id === requestId);
  if (!knownRejection) throw new ControlDispatchUnconfirmed(requestId);
  rejectUnconfirmedDispatch(requestId);
  return readOperatorJson(response, "JobSift control request failed.");
}
