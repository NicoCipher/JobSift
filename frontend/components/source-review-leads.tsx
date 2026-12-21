"use client";

import { useEffect, useState } from "react";
import { ExternalLink } from "@/components/external-link";
import { OperatorNotice } from "@/components/operator-notice";
import { UiIcon } from "@/components/ui-icon";
import {
  PROVIDER_LABELS,
  type SourceReviewLead,
  type SourceReviewStorageMode,
} from "@/lib/source-review";

type HistoryFilter = "all" | "current" | "expired";

type LoadState = {
  attempt: number;
  observedAt: string | null;
  storageMode: SourceReviewStorageMode | null;
  historyComplete: boolean;
  runsRecorded: number;
  total: number;
  activeCount: number;
  expiredCount: number;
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
  const [filter, setFilter] = useState<HistoryFilter>("all");
  const [state, setState] = useState<LoadState | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    async function load() {
      try {
        const response = await fetch("/api/control/source-review?include_expired=true", {
          cache: "no-store",
          signal: controller.signal,
        });
        const body = (await response.json()) as {
          data?: {
            storage_mode?: SourceReviewStorageMode;
            history_complete?: boolean;
            observed_at?: string | null;
            runs_recorded?: number;
            total?: number;
            active_count?: number;
            expired_count?: number;
            items?: SourceReviewLead[];
          };
          error?: { message?: string };
        };
        if (!response.ok || !Array.isArray(body.data?.items)) {
          throw new Error(body.error?.message ?? "Could not load unverified review leads.");
        }
        const items = body.data.items;
        const activeFallback = items.filter((item) => !item.expired).length;
        const expiredFallback = items.length - activeFallback;
        if (!controller.signal.aborted) {
          setState({
            attempt,
            observedAt: body.data.observed_at ?? null,
            storageMode: body.data.storage_mode ?? "transient_sealed_logs",
            historyComplete: body.data.history_complete === true,
            runsRecorded: typeof body.data.runs_recorded === "number" ? body.data.runs_recorded : 0,
            total: typeof body.data.total === "number" ? body.data.total : items.length,
            activeCount:
              typeof body.data.active_count === "number" ? body.data.active_count : activeFallback,
            expiredCount:
              typeof body.data.expired_count === "number"
                ? body.data.expired_count
                : expiredFallback,
            items,
          });
        }
      } catch (error) {
        if (!controller.signal.aborted) {
          setState({
            attempt,
            observedAt: null,
            storageMode: null,
            historyComplete: false,
            runsRecorded: 0,
            total: 0,
            activeCount: 0,
            expiredCount: 0,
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
  const visibleItems = items.filter((lead) => {
    if (filter === "current") return !lead.expired;
    if (filter === "expired") return lead.expired;
    return true;
  });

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
      ) : (
        <>
          {current.storageMode !== "durable_private_store" && (
            <OperatorNotice tone="warning" title="Temporary history only">
              <p>
                Older leads can disappear after 10 checks or 72 hours until private saved history
                is connected. No jobs were sent.
              </p>
            </OperatorNotice>
          )}

          {items.length === 0 ? (
            <p>No unverified leads saved for review yet.</p>
          ) : (
            <>
              <div className="review-toolbar" role="group" aria-label="Filter review lead history">
                <button
                  type="button"
                  className="secondary-action"
                  aria-pressed={filter === "all"}
                  onClick={() => setFilter("all")}
                >
                  All history ({current.total.toLocaleString()})
                </button>
                <button
                  type="button"
                  className="secondary-action"
                  aria-pressed={filter === "current"}
                  onClick={() => setFilter("current")}
                >
                  Current ≤72h ({current.activeCount.toLocaleString()})
                </button>
                <button
                  type="button"
                  className="secondary-action"
                  aria-pressed={filter === "expired"}
                  onClick={() => setFilter("expired")}
                >
                  Expired &gt;72h ({current.expiredCount.toLocaleString()})
                </button>
              </div>
              <p>
                Showing <strong>{visibleItems.length.toLocaleString()}</strong> of{" "}
                <strong>{current.total.toLocaleString()}</strong> unverified lead
                {current.total === 1 ? "" : "s"}
                {current.runsRecorded > 0
                  ? ` across ${current.runsRecorded.toLocaleString()} check${current.runsRecorded === 1 ? "" : "s"}`
                  : ""}
                {current.observedAt
                  ? ` · Latest check ${new Intl.DateTimeFormat(undefined, {
                      dateStyle: "medium",
                      timeStyle: "short",
                    }).format(new Date(current.observedAt))}`
                  : ""}
                .
              </p>
              {visibleItems.length === 0 ? (
                <p>No unverified leads match this filter.</p>
              ) : (
                <div className="review-list">
                  {visibleItems.map((lead) => (
                    <article
                      className="review-job"
                      key={lead.id}
                      data-expired={lead.expired ? "true" : "false"}
                    >
                      <div className="review-job-main">
                        <div>
                          <div className="review-job-title">
                            <h4>{lead.title}</h4>
                            <span className="status needs_review">Needs review</span>
                            {lead.expired && (
                              <span className="status expired">
                                Expired (&gt;72h) — history only
                              </span>
                            )}
                          </div>
                          <div className="review-evidence">
                            <span>{PROVIDER_LABELS[lead.provider]}</span>
                            <span>{formatTime(lead.posting_signal)}</span>
                            <span>{humanReason(lead.review_reason)}</span>
                            {lead.seen_count && lead.seen_count > 1 ? (
                              <span>Seen {lead.seen_count} times</span>
                            ) : null}
                          </div>
                        </div>
                        <div className="review-job-actions">
                          <ExternalLink href={lead.url}>Open job</ExternalLink>
                        </div>
                      </div>
                    </article>
                  ))}
                </div>
              )}
            </>
          )}
        </>
      )}
    </section>
  );
}
