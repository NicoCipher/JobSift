import { NextRequest, NextResponse } from "next/server";
import {
  OWNER_COOKIE,
  newOwnerSession,
  ownerAuthConfigured,
  validOwnerAccessKey,
  validOwnerLoginOrigin,
} from "../../../../lib/owner-auth";

export const dynamic = "force-dynamic";
const noStore = { "Cache-Control": "no-store" };

function error(status: number, code: string, message: string) {
  return NextResponse.json({ error: { code, message } }, { status, headers: noStore });
}

export async function POST(request: NextRequest) {
  const origin = request.headers.get("origin");
  if (!origin || !validOwnerLoginOrigin(request)) {
    return NextResponse.json(
      { error: { code: "FORBIDDEN", message: "Invalid owner sign-in origin." } },
      { status: 403, headers: { "Cache-Control": "no-store" } },
    );
  }
  if (!ownerAuthConfigured()) {
    return error(503, "OWNER_AUTH_NOT_CONFIGURED", "Owner authentication is not configured.");
  }
  const type = request.headers.get("content-type") ?? "";
  if (!type.startsWith("application/x-www-form-urlencoded") &&
      !type.startsWith("multipart/form-data")) {
    return NextResponse.json(
      { error: { code: "VALIDATION_ERROR", message: "Submit the owner access key as form data." } },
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
    return error(401, "OWNER_AUTH_REQUIRED", "Invalid owner access key.");
  }
  const session = newOwnerSession();
  if (!session) {
    return error(503, "OWNER_AUTH_NOT_CONFIGURED", "Owner authentication is not configured.");
  }
  const response = NextResponse.json({ authenticated: true }, { headers: noStore });
  response.cookies.set(OWNER_COOKIE, session, {
    httpOnly: true,
    secure: new URL(origin).protocol === "https:",
    sameSite: "strict",
    path: "/",
    maxAge: 24 * 60 * 60,
  });
  return response;
}
