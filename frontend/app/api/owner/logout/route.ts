import { NextRequest, NextResponse } from "next/server";
import { OWNER_COOKIE, ownerApiGuard, validOwnerLoginOrigin } from "../../../../lib/owner-auth";

export async function POST(request: NextRequest) {
  const denied = ownerApiGuard(request);
  if (denied) return denied;
  const origin = request.headers.get("origin");
  if (!origin || !validOwnerLoginOrigin(request)) {
    return new NextResponse(null, { status: 403, headers: { "Cache-Control": "no-store" } });
  }
  const response = NextResponse.redirect(new URL("/owner-login", origin), 303);
  response.headers.set("Cache-Control", "no-store");
  response.cookies.set(OWNER_COOKIE, "", {
    httpOnly: true, secure: origin.startsWith("https:"), sameSite: "strict", path: "/", maxAge: 0,
  });
  return response;
}
