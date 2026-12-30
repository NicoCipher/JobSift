import { redirect } from "next/navigation";
import { operatorMode } from "@/lib/api/client";
import { ownerAuthConfigured, ownerAuthRequired } from "../../lib/owner-auth";
import { OperatorNotice } from "@/components/operator-notice";
import { UiIcon } from "@/components/ui-icon";

// Dynamic and no-store: never cache an authenticated operator response.
export const dynamic = "force-dynamic";
export const metadata = { title: "JobSift Owner Sign-In" };

export default async function OwnerLogin({ searchParams }: {
  searchParams: Promise<{ error?: string }>;
}) {
  if (!ownerAuthRequired()) redirect(operatorMode ? "/dashboard" : "/operations");
  const { error } = await searchParams;
  const configured = ownerAuthConfigured();
  return (
    <div className="section-content owner-entry">
      <div className="owner-entry-icon"><UiIcon name="lock" size={24} /></div>
      <p className="page-eyebrow">PRIVATE OPERATOR ACCESS</p>
      <h1>Unlock JobSift</h1>
      <p style={{ color: "var(--muted)", fontSize: "0.9375rem" }}>
        Sign in to check sourcing health, review held jobs, and manage connected Google Sheets.
      </p>
      {!configured ? (
        <OperatorNotice tone="error" title="Owner access is not configured"><p>The server-only owner credentials must be configured before sign-in can work. No private controls are available.</p></OperatorNotice>
      ) : (
        <form method="POST" action="/api/owner/session">
          <label htmlFor="owner-access-key">Owner access key</label>
          <input id="owner-access-key" name="access_key" type="password"
            autoComplete="current-password" required minLength={43} maxLength={43}
            placeholder="Paste 43-character owner key"
            aria-describedby="owner-key-help" aria-invalid={error === "invalid"} />
          <p id="owner-key-help" className="metadata">Use the private access key from your password manager.</p>
          {error === "invalid" ? <OperatorNotice tone="error" title="That access key did not work"><p>Check the key and try again. No access was granted.</p></OperatorNotice> : null}
          <button type="submit"><UiIcon name="lock" size={18} /> Unlock JobSift</button>
        </form>
      )}
    </div>
  );
}
