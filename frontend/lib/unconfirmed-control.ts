/**
 * A lost dispatch reply may still have started the worker. Preserve only its
 * validated public correlation UUID across reloads and same-browser tabs;
 * never store payloads, profiles, links, credentials or a permission to retry.
 */
export const UNCONFIRMED_DISPATCH_PREFIX = "jobsift:unconfirmed-dispatch:v1:";
const REQUEST_ID = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;

export function readUnconfirmedDispatch(): string | null {
  try {
    const storage = window.localStorage;
    for (let i = 0; i < storage.length; i++) {
      const key = storage.key(i);
      if (key?.startsWith(UNCONFIRMED_DISPATCH_PREFIX)) {
        const requestId = key.slice(UNCONFIRMED_DISPATCH_PREFIX.length);
        if (REQUEST_ID.test(requestId) && storage.getItem(key) === "1") return requestId.toLowerCase();
      }
    }
  } catch {
    // A browser may disable storage; the in-memory hold still applies.
  }
  return null;
}

export function rememberUnconfirmedDispatch(requestId: string): boolean {
  if (!REQUEST_ID.test(requestId)) return false;
  try {
    // One key per request: recording another hold cannot overwrite the first.
    const key = UNCONFIRMED_DISPATCH_PREFIX + requestId.toLowerCase();
    window.localStorage.setItem(key, "1");
    return window.localStorage.getItem(key) === "1";
  } catch {
    // A new browser command is not sent unless its hold can be recorded.
    return false;
  }
}

/** Notify another held tab that this exact request definitely did not launch. */
export function rejectUnconfirmedDispatch(requestId: string) {
  if (!REQUEST_ID.test(requestId)) return;
  try {
    const key = UNCONFIRMED_DISPATCH_PREFIX + requestId.toLowerCase();
    window.localStorage.setItem(key, "rejected");
    window.localStorage.removeItem(key);
  } catch {
    // Failure to clear storage leaves any other tab held, never auto-retries.
  }
}

export function clearUnconfirmedDispatch(requestId: string) {
  if (!REQUEST_ID.test(requestId)) return;
  try {
    window.localStorage.removeItem(UNCONFIRMED_DISPATCH_PREFIX + requestId.toLowerCase());
  } catch {
    // Storage may be disabled. Do not turn this into a new dispatch.
  }
}
