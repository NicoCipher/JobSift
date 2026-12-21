"use client";

import { useEffect, useState } from "react";
import { ExternalLink } from "@/components/external-link";
import { OperatorNotice } from "@/components/operator-notice";
import { UiIcon } from "@/components/ui-icon";
import {
  PROVIDER_LABELS,
  type SourceReviewLead,
} from "@/lib/source-review";

type LoadState = {
  attempt: number;
  observedAt: string | null;
  items?: SourceReviewLead[];
  error?: string;
};

function formatTime(value: string | null) {
  if (!value) return "Date unverified";
  const parsed = Date.parse(value);
  if (!Number.isFinite(parsed)) return "Date unverified";
  return `Listed ${new Intl.DateTimeFormat(undefined, {
    dateStyle: "medium",
    timeStyle: "short",
  }).format(new Date(parsed))}`;
}

function humanReason(reason: string) {
  if (reason === "needs_original_date_proof") return "Original posting date needs verification";
  if (reason === "advertised_date_only") return "Feed date only — first posting date unverified";
  if (reason === "published_date_not_original_vacancy_proof") {
    return "Published date does not prove original opening";
  }
  const normalized = reason.replaceAll("_", " ").trim();
  return normalized ? normalized.charAt(0).toUpperCase() + normalized.slice(1) : "Needs review";
}

export function SourceReviewLeads() {
  const [attempt, setAttempt] = useState(0);
  const [state, setState] = useState<LoadState | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    async function load() {
      try {
        const response = await fetch("/api/control/source-review", {
          cache: "no-store",
          signal: controller.signal,
        });
        const body = (await response.json()) as {
          data?: { observed_at?: string | null; items?: SourceReviewLead[] };
          error?: { message?: string };
        };
        if (!response.ok || !Array.isArray(body.data?.items)) {
          throw new Error(body.error?.message ?? "Could not load unverified review leads.");
        }
        if (!controller.signal.aborted) {
          setState({
            attempt,
            observedAt: body.data.observed_at ?? null,
            items: body.data.items,
          });
        }
      } catch (error) {
        if (!controller.signal.aborted) {
          setState({
            attempt,
            observedAt: null,
            error:
              error instanceof Error
                ? error.message
                : "Could not load unverified review leads.",
          });
        }
      }
    }
    void load();
    return () => controller.abort();
  }, [attempt]);

  const current = state?.attempt === attempt ? state : null;
  const items = current?.items ?? [];

  return (
    <section
      className="section-block"
      aria-labelledby="source-review-heading"
      data-review-scope="unverified-leads"
    >
      <div className="review-batch-head">
        <div>
          <h3 id="source-review-heading">
            <UiIcon name="review" size={19} /> Needs Review — Unverified leads
          </h3>
          <p>
            These links are kept separate from verified jobs and cannot be sent to client Sheets.
          </p>
        </div>
        <button
          type="button"
          className="secondary-action"
          onClick={() => setAttempt((value) => value + 1)}
        >
          <UiIcon name="refresh" size={16} /> Refresh leads
        </button>
      </div>

      {!current ? (
        <p role="status">Loading unverified leads…</p>
      ) : current.error ? (
        <OperatorNotice
          tone="error"
          title="Couldn't load unverified leads"
          onRetry={() => setAttempt((value) => value + 1)}
        >
          <p>{current.error}</p>
          <p>No jobs were sent.</p>
        </OperatorNotice>
      ) : items.length === 0 ? (
        <p>No current unverified leads waiting for review.</p>
      ) : (
        <>
          <p>
            Showing <strong>{items.length.toLocaleString()}</strong> unverified lead
            {items.length === 1 ? "" : "s"}
            {current.observedAt
              ? ` · Latest check ${new Intl.DateTimeFormat(undefined, {
                  dateStyle: "medium",
                  timeStyle: "short",
                }).format(new Date(current.observedAt))}`
              : ""}
            .
          </p>
          <div className="review-list">
            {items.map((lead) => (
              <article className="review-job" key={lead.id}>
                <div className="review-job-main">
                  <div>
                    <div className="review-job-title">
                      <h4>{lead.title}</h4>
                      <span className="status needs_review">Needs review</span>
                    </div>
                    <div className="review-evidence">
                      <span>{PROVIDER_LABELS[lead.provider]}</span>
                      <span>{formatTime(lead.posting_signal)}</span>
                      <span>{humanReason(lead.review_reason)}</span>
                    </div>
                  </div>
                  <div className="review-job-actions">
                    <ExternalLink href={lead.url}>Open job</ExternalLink>
                  </div>
                </div>
              </article>
            ))}
          </div>
        </>
      )}
    </section>
  );
}
