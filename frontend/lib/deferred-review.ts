import { createHmac, timingSafeEqual } from "node:crypto";

const lifetime = 5 * 60_000;
const scopePattern = /^[0-9a-f]{16}$/;

export function deferredReviewEnabled() {
  return process.env.JOBSIFT_DEFERRED_REVIEW_READ_ENABLED === "1";
}

function signature(secret: string, requestId: string, scope: string, expires: string) {
  return createHmac("sha256", secret).update(
    `jobsift-deferred-review-ticket-v1:${requestId}:${scope}:${expires}`,
  ).digest("base64url");
}

export function issueDeferredReviewTicket(secret: string, requestId: string, scope: string) {
  const expires = String(Date.now() + lifetime);
  return `${scope}.${expires}.${signature(secret, requestId, scope, expires)}`;
}

export function deferredReviewTicketProfile(secret: string, requestId: string, ticket: string): string | null {
  const [scope, expires, mac, ...rest] = ticket.split(".");
  const now = Date.now();
  if (!secret || rest.length || !scopePattern.test(scope) || !/^\d{13}$/.test(expires)
    || Number(expires) < now || Number(expires) > now + lifetime || !/^[A-Za-z0-9_-]{43}$/.test(mac)) return null;
  const expected = Buffer.from(signature(secret, requestId, scope, expires));
  return timingSafeEqual(expected, Buffer.from(mac)) ? scope : null;
}
