import { randomUUID } from "node:crypto";
import { NextRequest, NextResponse } from "next/server";
import { ownerApiGuard } from "../../../../lib/owner-auth";

export const dynamic = "force-dynamic";

function bridgeError(code: "VALIDATION_ERROR" | "EVIDENCE_UNAVAILABLE", message: string, status: number) {
  const requestId = randomUUID();
  const retryable = code === "EVIDENCE_UNAVAILABLE";
  return NextResponse.json({
    error: {
      code, message, request_id: requestId, retryable,
      details: retryable ? { recovery: "retry_later" } : {
        fields: [{ path: "path", code: "invalid", message: "Invalid resource path." }],
      },
    },
  }, { status, headers: {
    "Cache-Control": "no-store", "X-Request-ID": requestId,
    "X-Content-Type-Options": "nosniff",
  } });
}

async function read(request: NextRequest, context: { params: Promise<{ path: string[] }> }) {
  const ownerDenied = ownerApiGuard(request);
  if (ownerDenied) return ownerDenied;
  const base = process.env.JOBSIFT_SERVICE_URL;
  if (!base || !/^http:\/\/127\.0\.0\.1:\d+$/.test(base)) {
    return bridgeError("EVIDENCE_UNAVAILABLE", "Local operator service is not configured.", 503);
  }
  const { path } = await context.params;
  if (!path.length || path.some((part) => !part || part === "." || part === ".." || /[\\/\u0000-\u001f\u007f]/.test(part))) {
    return bridgeError("VALIDATION_ERROR", "Invalid resource path.", 400);
  }
  const upstream = new URL(`/api/v1/${path.map(encodeURIComponent).join("/")}`, base);
  upstream.search = request.nextUrl.search;
  try {
    const response = await fetch(upstream, {
      method: "GET",
      cache: "no-store",
      signal: AbortSignal.timeout(10000),
      headers: { Host: new URL(base).host },
    });
    // Preserve only the documented evidence/recovery headers. Never proxy
    // upstream cookies, authorization, debug headers or cache directives.
    const headers = new Headers({
      "Content-Type": "application/json", "Cache-Control": "no-store",
      "X-Content-Type-Options": "nosniff",
    });
    for (const name of ["X-Request-ID", "Retry-After", "ETag"]) {
      const value = response.headers.get(name);
      if (value !== null) headers.set(name, value);
    }
    return new NextResponse(response.body, { status: response.status, headers });
  } catch {
    return bridgeError("EVIDENCE_UNAVAILABLE", "Local operator service is unavailable.", 503);
  }
}

export { read as GET };
