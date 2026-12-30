import { createLoginLimit } from "../../../../lib/login-limit";
import { NextRequest, NextResponse } from "next/server";
import { operatorMode } from "../../../../lib/api/client";
import {
  OWNER_COOKIE,
  newOwnerSession,
  ownerAuthConfigured,
  validOwnerAccessKey,
  validOwnerLoginOrigin,
} from "../../../../lib/owner-auth";

export const dynamic = "force-dynamic";

const retryAfter = createLoginLimit();

function reportFailure(reason: string) {
  console.warn(JSON.stringify({ event: "owner_login_failed", reason }));
}

export async function POST(request: NextRequest) {
  const origin = request.headers.get("origin");
  if (!origin || !validOwnerLoginOrigin(request)) {
    reportFailure("origin");
    return NextResponse.json(
      { error: { code: "FORBIDDEN", message: "Invalid owner sign-in origin." } },
      { status: 403, headers: { "Cache-Control": "no-store" } },
    );
  }
  if (!ownerAuthConfigured()) {
    return NextResponse.redirect(new URL("/owner-login?error=setup", origin), 303);
  }
  const seconds = retryAfter();
  if (seconds) {
    reportFailure("rate_limit");
    return NextResponse.json(
      { error: { code: "RATE_LIMITED", message: "Too many sign-in attempts. Try again in a minute." } },
      { status: 429, headers: { "Cache-Control": "no-store", "Retry-After": String(seconds) } },
    );
  }
  const type = request.headers.get("content-type") ?? "";
  if (!type.startsWith("application/x-www-form-urlencoded") &&
      !type.startsWith("multipart/form-data")) {
    reportFailure("format");
    return NextResponse.json(
      { error: { code: "VALIDATION_ERROR", message: "Use the owner sign-in form." } },
      { status: 400, headers: { "Cache-Control": "no-store" } },
    );
  }
  let key: unknown;
  try {
    const form = await request.formData();
    key = form.get("access_key");
  } catch {
    key = null;
  }
  if (typeof key !== "string" || !validOwnerAccessKey(key)) {
    reportFailure("invalid_key");
    return NextResponse.redirect(new URL("/owner-login?error=invalid", origin), 303);
  }
  const session = newOwnerSession();
  if (!session) {
    return NextResponse.redirect(new URL("/owner-login?error=setup", origin), 303);
  }
  const response = NextResponse.redirect(new URL(operatorMode ? "/dashboard" : "/operations", origin), 303);
  response.headers.set("Cache-Control", "no-store");
  response.cookies.set(OWNER_COOKIE, session, {
    httpOnly: true,
    secure: new URL(origin).protocol === "https:",
    sameSite: "strict",
    path: "/",
    maxAge: 24 * 60 * 60,
  });
  return response;
}
