import { NextRequest, NextResponse } from "next/server";
import { OWNER_COOKIE, isOwner, ownerAuthConfigured, validOwnerLoginOrigin } from "../../../../lib/owner-auth";
import { googleOwnerServerConfig, handleGoogleOwnerAction } from "../../../../lib/google-sheet-owner-server";
import { GoogleSetupHeld } from "../../../../lib/google-sheet-owner-access";

export const dynamic = "force-dynamic";
export const runtime = "nodejs";
function reply(data: unknown, status = 200) {
  return NextResponse.json(data, { status, headers: { "Cache-Control": "no-store", "Referrer-Policy": "no-referrer" } });
}
function reject(code: string, status: number) {
  return reply({ error: { code, message: "Google Sheet setup could not be confirmed." } }, status);
}
function originFor(request: NextRequest) {
  const origin = process.env.JOBSIFT_GOOGLE_OWNER_ORIGIN ?? "";
  try {
    return new URL(origin).host === request.headers.get("host") ? origin : "";
  } catch { return ""; }
}
export async function GET(request: NextRequest) {
  if (!ownerAuthConfigured() || !isOwner(request)) return reject("OWNER_AUTH_REQUIRED", 401);
  const config = googleOwnerServerConfig(process.env, originFor(request));
  return config ? reply({ available: true, config: config.public }) : reply({ available: false });
}
export async function POST(request: NextRequest) {
  if (!ownerAuthConfigured() || !isOwner(request)) return reject("OWNER_AUTH_REQUIRED", 401);
  if (!validOwnerLoginOrigin(request) || request.headers.get("origin") !== originFor(request) ||
      request.headers.get("x-requested-with") !== "XMLHttpRequest") return reject("FORBIDDEN", 403);
  const config = googleOwnerServerConfig(process.env, originFor(request));
  if (!config) return reject("GOOGLE_OWNER_SETUP_UNAVAILABLE", 503);
  if (request.headers.get("content-type")?.split(";")[0].trim() !== "application/json" || !request.body) {
    return reject("VALIDATION_ERROR", 400);
  }
  try {
    const reader = request.body.getReader(), decoder = new TextDecoder("utf-8", { fatal: true });
    let length = 0, text = "";
    try {
      while (true) {
        const data = await reader.read();
        if (data.done) break;
        length += data.value.byteLength;
        if (length > 16384) { await reader.cancel(); return reject("VALIDATION_ERROR", 400); }
        text += decoder.decode(data.value, { stream: true });
      }
    } finally { reader.releaseLock(); }
    const value = JSON.parse(text + decoder.decode());
    return reply(await handleGoogleOwnerAction({ config, ownerCookie: request.cookies.get(OWNER_COOKIE)!.value,
      value, fetcher: fetch }));
  } catch (error) {
    // Never log OAuth code, token, request body, provider exception or response.
    return reject(error instanceof GoogleSetupHeld ? error.code : "GOOGLE_RESPONSE_UNCONFIRMED", 409);
  }
}
