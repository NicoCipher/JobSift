"use client";

import { useEffect, useState } from "react";
import { ExternalLink } from "@/components/external-link";
import { readOperatorJson } from "@/lib/operator-response";

type Candidate = { title: string; company: string; application_link: string; expires_at: string };

export function DeferredReview({ profile, capability }: { profile: string; capability: string }) {
  const [items, setItems] = useState<Candidate[] | null>(null);
  const [loading, setLoading] = useState(false);
  const [message, setMessage] = useState("");
  const [time, setTime] = useState(0);

  useEffect(() => {
    if (!items?.length) return;
    const next = Math.min(...items.map((item) => Date.parse(item.expires_at)).filter((t) => t > time));
    if (!Number.isFinite(next)) return;
    const timer = window.setTimeout(() => setTime(Date.now()), Math.max(0, next - Date.now() + 10));
    return () => window.clearTimeout(timer);
  }, [items, time]);

  async function load() {
    setLoading(true);
    setItems(null);
    setMessage("");
    try {
      const response = await fetch("/api/control/review", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ evidence_kind: "deferred", profile_id: profile, profile_capability: capability }),
      });
      const { data } = await readOperatorJson(response, "Could not start the unverified jobs read.") as {
        data?: { control_request_id?: unknown; deferred_ticket?: unknown };
      };
      if (typeof data?.control_request_id !== "string" || typeof data.deferred_ticket !== "string") {
        throw new Error("Could not confirm the unverified jobs request.");
      }
      const url = "/api/control/review?evidence_kind=deferred&control_request_id=" + encodeURIComponent(data.control_request_id);
      for (let attempt = 0; attempt < 45; attempt++) {
        if (attempt) await new Promise((done) => window.setTimeout(done, attempt < 8 ? 1500 : 5000));
        const result = await readOperatorJson(await fetch(url, {
          cache: "no-store",
          headers: { "x-jobsift-deferred-ticket": data.deferred_ticket },
        }), "Could not load unverified jobs.") as {
          data?: { state?: string; deferred?: { profile_id?: string; items?: Candidate[] } };
        };
        if (result.data?.state === "failed") throw new Error("Could not verify the private review read. Try again.");
        if (result.data?.state === "ready") {
          if (result.data.deferred?.profile_id !== profile || !Array.isArray(result.data.deferred.items)) {
            throw new Error("JobSift could not confirm these candidates belong to this client.");
          }
          setTime(Date.now());
          setItems(result.data.deferred.items);
          return;
        }
      }
      throw new Error("Unverified jobs were not ready in time. Try again.");
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "Could not load unverified jobs.");
    } finally {
      setLoading(false);
    }
  }

  const activeItems = items?.filter((item) => Date.parse(item.expires_at) > time);
  return (
    <section className="review-batch" aria-label="Unverified candidates">
      <p>These leads are not ready to send. The employer&apos;s original posting date and whether applications are open have not been confirmed.</p>
      <button type="button" disabled={loading} onClick={() => void load()}>
        {loading ? "Checking private candidates…" : items === null ? "Load unverified jobs" : "Refresh unverified jobs"}
      </button>
      {message ? <p role="alert">{message}</p> : null}
      {activeItems ? (
        activeItems.length ? <ul aria-label="Unverified jobs">{activeItems.map((item) => (
          <li key={item.application_link}>
            <strong>{item.title}</strong> · {item.company} · Unverified{" "}
            <ExternalLink href={item.application_link}>Open employer posting</ExternalLink>
          </li>
        ))}</ul> : <p>No current unverified candidates for this client.</p>
      ) : null}
    </section>
  );
}
