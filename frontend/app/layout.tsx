import type { Metadata, Viewport } from "next";
import { cookies } from "next/headers";
import { Shell } from "@/components/shell";
import { api, liveMode, operatorMode } from "@/lib/api/client";
import { OWNER_COOKIE, ownerAuthConfigured, ownerAuthRequired, validOwnerSessionCookie } from "@/lib/owner-auth";
import "@/styles/global.css";
import "@/styles/obsidian-system.css";
import "@/styles/control-room.css";

export const dynamic = "force-dynamic";
export const viewport: Viewport = {
  width: "device-width",
  initialScale: 1,
  viewportFit: "cover",
  themeColor: operatorMode ? "#0B0E14" : "#f7f8fa",
};
export const metadata: Metadata = {
  title: { default: "JobSift · Search, Verify & Deliver", template: "%s · JobSift" },
  description: operatorMode
    ? "JobSift private operator workspace for remote software engineering job sourcing, verification and Sheet delivery."
    : liveMode
      ? "Read-only JobSift operator frontend for registered local service evidence."
      : "Read-only JobSift operator frontend using visibly fictional development evidence.",
};

const preferenceScript = `(function(){try{var p=JSON.parse(localStorage.getItem('jobsift-presentation')||'{}');if(['light','dark','system'].includes(p.theme))document.documentElement.dataset.theme=p.theme;if(['default','compact','comfortable'].includes(p.density))document.documentElement.dataset.density=p.density}catch(e){}})()`;

export default async function RootLayout({
  children,
}: {
  children: React.ReactNode;
}) {
  // The unauthenticated sign-in route is intentionally allowed by the proxy.
  // In explicit local-service mode it must not render or serialize any private
  // service context until the same owner cookie required by the BFF is valid.
  const signedIn = ownerAuthRequired() && ownerAuthConfigured() &&
    validOwnerSessionCookie((await cookies()).get(OWNER_COOKIE)?.value);
  const shellContext = operatorMode || (liveMode && ownerAuthRequired() && !signedIn)
    ? null
    : await (async () => {
        const session = await api.getSession();
        const client = await api.getClient(session.data.client_scopes[0].client_id);
        return { session: session.data, client: client.data };
      })();

  return (
    <html lang="en" data-jobsift-operator={operatorMode ? "true" : "false"} suppressHydrationWarning>
      <head>
        <meta name="color-scheme" content={operatorMode ? "dark light" : "light dark"} />
        <script dangerouslySetInnerHTML={{ __html: preferenceScript }} />
      </head>
      <body>
        <Shell
          client={shellContext?.client ?? null}
          session={shellContext?.session ?? null}
        >
          {children}
          {signedIn && (
            <form method="post" action="/api/owner/logout" className="owner-signout-row">
              <span className="metadata">Private owner session</span>
              <button type="submit" className="owner-signout-btn">Sign out</button>
            </form>
          )}
        </Shell>
      </body>
    </html>
  );
}
