import { API_ERROR_CODES, type ApiError, type ApiErrorCode } from "../contracts/service";

export class ServiceError extends Error {
  constructor(
    public status: number,
    public body: ApiError,
    public retryAfter: string | null = null,
  ) {
    super(body.error.message);
  }
}

const codes = new Set<string>(API_ERROR_CODES);
const recoveryByCode: Partial<Record<ApiErrorCode, string>> = {
  SNAPSHOT_EXPIRED: "refresh_snapshot",
  EVIDENCE_SCOPE_UNAVAILABLE: "adjust_request",
  EVIDENCE_UNAVAILABLE: "retry_later",
  SOURCE_UNAVAILABLE: "retry_later",
  RATE_LIMITED: "retry_later",
  REPRESENTATION_UNAVAILABLE: "choose_postings",
  INVALID_CURSOR: "restart_traversal",
};

function isRecord(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function isValidationField(value: unknown): boolean {
  return isRecord(value)
    && Object.keys(value).every((key) => ["path", "code", "message"].includes(key))
    && typeof value.path === "string" && typeof value.code === "string"
    && typeof value.message === "string";
}

export function isServiceErrorBody(value: unknown): value is ApiError {
  if (!isRecord(value) || !isRecord(value.error)) return false;
  const error = value.error;
  if (
    typeof error.code !== "string" || !codes.has(error.code)
    || typeof error.message !== "string"
    || typeof error.request_id !== "string" || !error.request_id
    || typeof error.retryable !== "boolean" || !isRecord(error.details)
    || !Object.keys(value).every((key) => key === "error")
    || !Object.keys(error).every((key) =>
      ["code", "message", "request_id", "retryable", "details"].includes(key))
  ) return false;

  // The read service exposes only the documented recovery or validation
  // fields. Unexpected details must not be treated as trusted typed evidence.
  const expected = recoveryByCode[error.code as ApiErrorCode];
  const details = error.details;
  if (expected !== undefined) {
    return Object.keys(details).every((key) => key === "recovery")
      && details.recovery === expected;
  }
  if (error.code === "VALIDATION_ERROR") {
    return Object.keys(details).every((key) => key === "fields")
      && Array.isArray(details.fields) && details.fields.every(isValidationField);
  }
  return Object.keys(details).length === 0;
}
