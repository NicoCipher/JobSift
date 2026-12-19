"use client";

import { useEffect, useState } from "react";
import type { TeamtailorLead } from "@/lib/teamtailor-review";

export function TeamtailorReview() {
  const [attempt, retry] = useState(0);
  const [loaded, setLoaded] = useState<{ attempt: number; items?: TeamtailorLead[] } | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    async function load() {
      try {
        const response = await fetch("/api/control/teamtailor-review", { signal: controller.signal, cache: "no-store" });
        const result = await response.json();
        if (!response.ok || !Array.isArray(result.items)) throw new Error("Review unavailable");
        if (!controller.signal.aborted) setLoaded({ attempt, items: result.items });
      } catch {
        if (!controller.signal.aborted) setLoaded({ attempt });
      }
    }
    void load();
    return () => controller.abort();
  }, [attempt]);

  const current = loaded?.attempt === attempt ? loaded : null;
  return (
    <section className="section-block" aria-labelledby="teamtailor-review-heading">
      <h2 id="teamtailor-review-heading">Teamtailor · Needs review</h2>
      <p>First posting date is unverified. These leads cannot be sent to client Sheets from here.</p>
      {!current ? <p role="status">Loading Teamtailor leads…</p> : !current.items ? (
        <p role="status">Could not load Teamtailor leads. <button type="button" onClick={() => retry(attempt + 1)}>Retry</button></p>
      ) : current.items.length === 0 ? <p>No current Teamtailor leads to review.</p> : (
        <ul>
          {current.items.map((lead) => (
            <li key={lead.listing_url}>
              <a href={lead.listing_url} target="_blank" rel="noopener noreferrer">{lead.title}</a>
              <div>
                Advertised <time dateTime={lead.advertised_at}>
                  {new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" }).format(new Date(lead.advertised_at))}
                </time>
                {" · Employer-listed regions: "}{lead.regions.join(", ")}
              </div>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
