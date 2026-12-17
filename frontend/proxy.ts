import { NextRequest, NextResponse } from "next/server";
import { ownerApiGuard } from "./lib/owner-auth";

export function proxy(request: NextRequest) {
  const path = request.nextUrl.pathname;
  // Retired web pages are not a login surface. No redirect to a removed page.
  if (!path.startsWith("/api/")) {
    return new NextResponse(null, { status: 404, headers: { "Cache-Control": "no-store" } });
  }
  if (path === "/api/owner/session") return NextResponse.next();
  return ownerApiGuard(request) ?? NextResponse.next();
}

export const config = {
  matcher: ["/((?!_next/static|_next/image|favicon.ico|robots.txt|sitemap.xml).*)"],
};
