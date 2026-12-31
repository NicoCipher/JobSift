"use client";

import Link from "next/link";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { operatorMode } from "@/lib/api/client";
import type { ManagedProfile } from "@/components/operations-control";
import { UiIcon } from "@/components/ui-icon";
import { ControlDispatchUnconfirmed, noEffectControlResult, readOperatorJson, sendWorkflowCommand } from "@/lib/operator-response";
import { clearUnconfirmedDispatch, readUnconfirmedDispatch, UNCONFIRMED_DISPATCH_PREFIX } from "@/lib/unconfirmed-control";
import { OperatorFeedback, OperatorNotice, OperatorTraceNotice } from "@/components/operator-notice";
import { DeferredReview } from "@/components/deferred-review";
import { ExternalLink } from "@/components/external-link";
import { useOperatorConfirmation } from "@/components/operator-confirmation";

type PendingItem = {
  ordinal: number;
  title: string;
  company: string;
  link: string | null;
  platform: string;
};

type FunnelSnapshot = {
  overall: Record<string, number>;
  age_buckets: Record<string, number>;
  delivery: Record<string, number>;
};

type ProfileSnapshot = {
  action: string;
  profile_id: string;
  profile_status: string | null;
  delivery_mode: string | null;
  daily_quota: number | null;
  sheet_status: string | null;
  delivered_today: number | null;
  batch_id: string | null;
  batch_status: string | null;
  requested_quota: number | null;
  selected_count: number | null;
  shortfall: number | null;
  pending_items: PendingItem[];
  pending_items_truncated: boolean;
  recovery_required: boolean;
  client_funnel: FunnelSnapshot | null;
  operator_managed: boolean;
  client_name: string | null;
  destination_name: string | null;
  sheet_handle: string | null;
  control_capability: string | null;
};

type OperatorSnapshot = {
  complete: boolean;
  observed_at: string | null;
  confirmed_control_request_id: string | null;
  confirmed_run?: {
    status: string;
    conclusion: string | null;
    run_number: number;
    url: string;
  } | null;
  state_error: string | null;
  control_trace?: unknown;
  run: {
    run_number: number;
    status: string;
    conclusion: string | null;
    updated_at: string;
    kind?: "inventory" | "delivery" | "configure" | "provision";
  } | null;
  profiles: ProfileSnapshot[];
  truncated: boolean;
};

type ControlStatus = {
  control_ready: boolean;
  inventory: { state: string };
  operator_snapshot: OperatorSnapshot;
  canonical_display_only?: boolean;
  canonical_profile_display?: {
    kind: "canonical_profile_display"; catalogue_complete: false; controls_available: false;
    observed_at: string; profile: { profile_id: string; client_name: string; destination_name: string;
      profile_status: "paused" | "active"; delivery_mode: "review" | "auto"; daily_quota: number; sheet_status: "ready" | "disabled" };
  };
  targeted_paused_registration?: {
    kind: "targeted_paused_registration";
    observed_at?: string;
    catalogue_complete: false;
    controls_available: false;
    profile: { profile_id: string; client_name: string; destination_name: string;
      profile_status: "paused"; delivery_mode: "review"; daily_quota: 1; sheet_status: "ready" };
  };
};

type ReviewItem = {
  ordinal: number;
  title: string;
  company: string;
  application_link: string | null;
  source: string;
  posted_at: string | null;
  age_hours: number | null;
  location: string | null;
  remote_status: string;
  decision: string;
  matched_reasons: string[];
  review_reasons: string[];
  evidence_verified: boolean;
  release_ready: boolean;
  warnings: string[];
};

type ReviewSnapshot = {
  observed_at: string;
  profile_id: string;
  batch_id: string;
  generation_id: string;
  batch_status: string;
  selected_count: number;
  requested_quota: number;
  freshness_limit_hours: number | null;
  safe_to_release: boolean;
  recovery_required: boolean;
  error: string | null;
  items: ReviewItem[];
};

type ReviewLoad = {
  state: "idle" | "queued" | "in_progress" | "ready" | "failed";
  requestId?: string;
  review?: ReviewSnapshot;
  message?: string;
};


function validControlRequestId(value: unknown): value is string {
  return (
    typeof value === "string" &&
    /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i.test(
      value,
    )
  );
}

async function readJson(response: Response) {
  return readOperatorJson(response, "JobSift request failed.");
}
function count(value: number | null | undefined) {
  return value === null || value === undefined ? "—" : value.toLocaleString();
}

function clientAnchor(profile: ManagedProfile) {
  const value = `${profile.client_name}-${profile.destination_name}`
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-|-$/g, "");
  return `client-${value || "workspace"}`;
}

function humanDecision(value: string) {
  if (value === "strong_match") return "Strong match";
  if (value === "possible_match") return "Possible match";
  if (value === "needs_review") return "Needs review";
  if (value === "reject") return "Rejected";
  return value.replaceAll("_", " ") || "Unknown";
}

function postingAge(item: ReviewItem) {
  if (item.age_hours === null) return "Age unknown";
  if (item.age_hours < 0) return "Posting time needs checking";
  if (item.age_hours < 1) return "Less than 1 hour old";
  if (item.age_hours < 24) return `${Math.floor(item.age_hours)}h old`;
  const days = Math.floor(item.age_hours / 24);
  const hours = Math.floor(item.age_hours % 24);
  return hours ? `${days}d ${hours}h old` : `${days}d old`;
}

function reasonText(reason: string) {
  const normalized = reason.replaceAll("_", " ").trim();
  return normalized ? normalized.charAt(0).toUpperCase() + normalized.slice(1) : "";
}

export function ClientWorkspace({
  profiles,
  surface,
  showDeferredReview = false,
}: {
  showDeferredReview?: boolean;
  profiles: ManagedProfile[];
  surface: "clients" | "review";
}) {
  const [status, setStatus] = useState<ControlStatus | null>(null);
  const { ask, confirmationDialog } = useOperatorConfirmation();
  const [statusError, setStatusError] = useState("");
  const [message, setMessage] = useState("");
  const [messageTone, setMessageTone] = useState<"error" | "warning" | "info" | "success">("info");
  const [busy, setBusy] = useState(false);
  const [awaitingFreshState, setAwaitingFreshState] = useState(false);
  const [reviews, setReviews] = useState<Record<string, ReviewLoad>>({});
  const [removed, setRemoved] = useState<Record<string, number[]>>({});
  const [reviewFilter, setReviewFilter] = useState<"all" | "ready" | "held">("all");
  const [copiedUrl, setCopiedUrl] = useState<string | null>(null);

  async function copyJobLink(url: string) {
    try {
      await navigator.clipboard.writeText(url);
      setCopiedUrl(url);
      window.setTimeout(() => {
        setCopiedUrl((current) => (current === url ? null : current));
      }, 1800);
    } catch {
      setMessageTone("warning");
      setMessage("Could not copy automatically. Use Open job to copy the official URL from your browser.");
    }
  }
  const pendingControlRequestId = useRef<string | null>(null);
  const uncertainRequestId = useRef<string | null>(null);
  const uncorrelatedHold = useRef(false);
  const statePollTimer = useRef<number | null>(null);
  const reviewPollTimer = useRef<number | null>(null);
  const mutationContext = useRef<{
    profileId?: string;
    expectedSent?: number;
    beforeDelivered?: number;
    clientName?: string;
  } | null>(null);

  const latestSnapshot = status?.operator_snapshot;
  const targeted = status?.targeted_paused_registration;
  const canonical = status?.canonical_profile_display;
  const canonicalOnly = status?.canonical_display_only === true;
  const targetedProfileId = canonical?.profile.profile_id ?? targeted?.profile.profile_id;
  const stateVerified =
    status !== null &&
    !statusError &&
    !awaitingFreshState &&
    !targeted && !canonicalOnly && !canonical &&
    latestSnapshot?.complete === true &&
    latestSnapshot?.truncated !== true;

  const configured = useMemo(() => {
    if (canonicalOnly) return [];
    const catalogue = new Map(
      profiles.map((profile) => [profile.profile_id, profile] as const),
    );
    for (const snapshot of latestSnapshot?.profiles ?? []) {
      if (
        snapshot.operator_managed &&
        snapshot.client_name &&
        snapshot.destination_name &&
        !catalogue.has(snapshot.profile_id)
      ) {
        catalogue.set(snapshot.profile_id, {
          profile_id: snapshot.profile_id,
          client_name: snapshot.client_name,
          destination_name: snapshot.destination_name,
        });
      }
    }
    return [...catalogue.values()].filter((profile) => profile.profile_id !== targetedProfileId).map((profile) => ({
      config: profile,
      state:
        latestSnapshot?.profiles.find(
          (snapshot) => snapshot.profile_id === profile.profile_id,
        ) ?? null,
    }));
  }, [profiles, latestSnapshot, targetedProfileId, canonicalOnly]);

  const pending = stateVerified
    ? configured.filter(
        ({ state }) => Boolean(state?.batch_id) && state?.delivery_mode === "review",
      )
    : [];

  const loadStatus = useCallback(async () => {
    try {
      const stored = readUnconfirmedDispatch();
      if (!pendingControlRequestId.current && stored) {
        pendingControlRequestId.current = stored;
        uncertainRequestId.current = stored;
        setAwaitingFreshState(true);
        setMessageTone("warning");
        setMessage(new ControlDispatchUnconfirmed(stored).message);
      }
      const requestId = pendingControlRequestId.current;
      const url = requestId
        ? `/api/control/status?control_request_id=${encodeURIComponent(requestId)}`
        : "/api/control/status";
      const response = await fetch(url, { cache: "no-store" });
      const body = (await readJson(response)) as { data: ControlStatus };
      setStatus(body.data);
      setStatusError("");
      const noEffect = requestId === pendingControlRequestId.current
        ? noEffectControlResult(body.data.operator_snapshot.control_trace, requestId) : null;
      if (noEffect && requestId) {
        clearUnconfirmedDispatch(requestId);
        pendingControlRequestId.current = readUnconfirmedDispatch();
        uncertainRequestId.current = pendingControlRequestId.current;
        setAwaitingFreshState(uncorrelatedHold.current || Boolean(pendingControlRequestId.current));
        mutationContext.current = null;
        setMessageTone(noEffect.tone);
        setMessage(noEffect.message);
        if (pendingControlRequestId.current || uncorrelatedHold.current) {
          setMessageTone("warning");
          setMessage(new ControlDispatchUnconfirmed(pendingControlRequestId.current).message);
        }
      } else if (
        requestId && pendingControlRequestId.current === requestId &&
        (uncertainRequestId.current !== requestId ||
          (body.data.operator_snapshot.confirmed_run?.status === "completed" &&
            Boolean(body.data.operator_snapshot.confirmed_run.conclusion))) &&
        body.data.operator_snapshot.complete === true &&
        !body.data.operator_snapshot.truncated &&
        body.data.operator_snapshot.confirmed_control_request_id === requestId
      ) {
        clearUnconfirmedDispatch(requestId);
        pendingControlRequestId.current = readUnconfirmedDispatch();
        uncertainRequestId.current = pendingControlRequestId.current;
        setAwaitingFreshState(uncorrelatedHold.current || Boolean(pendingControlRequestId.current));
        const context = mutationContext.current;
        mutationContext.current = null;
        const run = body.data.operator_snapshot.confirmed_run;
        if (run?.status === "completed" && run.conclusion === "failure") {
          setMessageTone("error");
          setMessage("JobSift reported a failed delivery operation. Inspect the current Sheet and client state before trying again; the result may be uncertain.");
        } else if (run?.status !== "completed" || run.conclusion !== "success") {
          setMessageTone("warning");
          setMessage("The new client state is available, but the operation result is not confirmed. Do not retry a Sheet delivery until it is verified.");
        } else if (context?.expectedSent && context.profileId) {
          const next = body.data.operator_snapshot.profiles.find(
            (profile) => profile.profile_id === context.profileId,
          );
          const delivered = next?.delivered_today ?? 0;
          const before = context.beforeDelivered ?? 0;
          if (!next?.batch_id && delivered >= before + context.expectedSent) {
            setMessageTone("success");
            setMessage(
              `${context.expectedSent} job${context.expectedSent === 1 ? "" : "s"} sent to ${context.clientName ?? "the client"}'s Sheet.`,
            );
          } else {
            setMessageTone("warning");
            setMessage(
              "JobSift finished the command. Check the client state below before taking another action.",
            );
          }
        } else {
          setMessageTone("success");
          setMessage("JobSift confirmed the updated client state.");
        }
        if (pendingControlRequestId.current || uncorrelatedHold.current) {
          setMessageTone("warning");
          setMessage(new ControlDispatchUnconfirmed(pendingControlRequestId.current).message);
        }
      }
      return body.data;
    } catch (error) {
      setStatusError(
        error instanceof Error ? error.message : "Could not load current client state.",
      );
      return null;
    }
  }, []);

  const pollForFreshState = useCallback((attempt = 0) => {
    function schedule(index: number) {
      if (statePollTimer.current !== null) window.clearTimeout(statePollTimer.current);
      const delay = index < 8 ? 1500 : 5000;
      statePollTimer.current = window.setTimeout(async () => {
        await loadStatus();
        if (pendingControlRequestId.current && index < 60) {
          schedule(index + 1);
        }
      }, delay);
    }
    schedule(attempt);
  }, [loadStatus]);

  useEffect(() => {
    let cancelled = false;
    function refresh() {
      void loadStatus().then(() => {
        if (!cancelled && pendingControlRequestId.current) pollForFreshState();
      });
    }
    function onStorage(event: StorageEvent) {
      if (!event.key?.startsWith(UNCONFIRMED_DISPATCH_PREFIX)) return;
      if (event.newValue === "rejected" &&
          event.key === UNCONFIRMED_DISPATCH_PREFIX + pendingControlRequestId.current) {
        pendingControlRequestId.current = null;
        uncertainRequestId.current = null;
        setAwaitingFreshState(uncorrelatedHold.current);
        setMessageTone("warning");
        setMessage("The command was not accepted. Check the current state before trying again.");
      }
      refresh();
    }
    refresh();
    window.addEventListener("storage", onStorage);
    return () => {
      cancelled = true;
      window.removeEventListener("storage", onStorage);
      if (statePollTimer.current !== null) window.clearTimeout(statePollTimer.current);
      if (reviewPollTimer.current !== null) window.clearTimeout(reviewPollTimer.current);
    };
  }, [loadStatus, pollForFreshState]);

  async function mutate(
    payload: Record<string, string>,
    context?: {
      profileId?: string;
      expectedSent?: number;
      beforeDelivered?: number;
      clientName?: string;
    },
  ) {
    const unresolved = readUnconfirmedDispatch();
    if (unresolved) {
      if (!pendingControlRequestId.current) {
        pendingControlRequestId.current = unresolved;
        uncertainRequestId.current = unresolved;
      }
      setAwaitingFreshState(true);
      setMessageTone("warning");
      setMessage(new ControlDispatchUnconfirmed(unresolved).message);
      pollForFreshState();
      return;
    }
    if (!stateVerified) {
      setMessageTone("error");
      setMessage(
        "Current client state is not verified. Refresh status and wait for the active JobSift operation to finish.",
      );
      return;
    }
    setBusy(true);
    setMessageTone("info");
    setMessage("");
    try {
      const body = (await sendWorkflowCommand(payload)) as {
        data?: { control_request_id?: unknown };
      };
      const requestId = body.data?.control_request_id;
      if (!validControlRequestId(requestId)) {
        uncorrelatedHold.current = true;
        setMessageTone("warning");
        setMessage(
          "Command accepted, but JobSift could not correlate the confirmation. Controls remain locked until you reload after it finishes.",
        );
        setAwaitingFreshState(true);
        return;
      }
      mutationContext.current = context ?? null;
      pendingControlRequestId.current = requestId.toLowerCase();
      uncertainRequestId.current = pendingControlRequestId.current;
      setAwaitingFreshState(true);
      setMessage("JobSift is applying the change…");
      pollForFreshState();
    } catch (error) {
      if (error instanceof ControlDispatchUnconfirmed) {
        mutationContext.current = context ?? null;
        pendingControlRequestId.current = error.controlRequestId;
        uncertainRequestId.current = error.controlRequestId;
        if (!error.controlRequestId) uncorrelatedHold.current = true;
        setAwaitingFreshState(true);
        setMessageTone("warning");
        setMessage(error.message);
        if (error.controlRequestId) pollForFreshState();
      } else {
        setMessageTone("error");
        setMessage(error instanceof Error ? error.message : "The JobSift command failed.");
      }
    } finally {
      setBusy(false);
    }
  }

  async function clientAction(
    config: ManagedProfile,
    state: ProfileSnapshot,
    operation: "pause" | "resume" | "sheet-check" | "sheet-enable" | "sheet-disable" | "run-now" | "set-quota" | "set-mode" | "set-timezone",
    value?: string,
  ) {
    if (
      operation === "pause" &&
      !(await ask({ title: "Pause deliveries?", description: `New deliveries to ${config.client_name} will stop until you resume them. Jobs already sent to the Sheet remain there.`, confirmLabel: "Pause client", tone: "danger" }))
    ) {
      return;
    }
    if (
      operation === "sheet-enable" &&
      !(await ask({ title: "Reconnect Google Sheet?", description: `JobSift will verify ${config.client_name}'s destination before it allows new deliveries. It will not send jobs as part of this check.`, confirmLabel: "Verify and enable" }))
    ) {
      return;
    }
    if (operation === "sheet-disable" && !(await ask({ title: "Disable this Google Sheet?", description: `New deliveries to ${config.client_name} will stop. Existing rows remain in the Sheet.`, confirmLabel: "Disable Sheet", tone: "danger" }))) return;
    if (operation === "set-quota" && (!value || !/^\d+$/.test(value) || Number(value) < 1 || Number(value) > 2000)) return;
    if (operation === "set-mode" && value !== "review" && value !== "auto") return;
    if (operation === "set-timezone" && !value?.trim()) return;
    if (operation === "set-mode" && value === "auto" && !(await ask({title:"Enable automatic delivery?",description:`Eligible verified jobs may be sent to ${config.client_name} without another manual review, within the existing delivery guards.`,confirmLabel:"Enable automatic delivery"}))) return;
    await mutate({
      command: "client-control",
      operation,
      profile_id: state.profile_id,
      profile_capability: state.control_capability ?? "",
      daily_quota: operation === "set-quota" ? value! : String(state.daily_quota ?? 100),
      delivery_mode: operation === "set-mode" ? value! : state.delivery_mode ?? "review",
      timezone: operation === "set-timezone" ? value!.trim() : "Africa/Lagos",
      batch_id: "",
    });
  }

  async function findJobs() {
    await mutate({
      command: "inventory-refresh",
      workday_targets: "25",
      workday_detail_concurrency: "4",
      yield_extra_budget: "100",
    });
  }

  async function pollReview(batchId: string, requestId: string, attempt = 0) {
    try {
      const response = await fetch(
        `/api/control/review?control_request_id=${encodeURIComponent(requestId)}`,
        { cache: "no-store" },
      );
      const body = (await readJson(response)) as {
        data: {
          state: string;
          review?: ReviewSnapshot;
          message?: string;
        };
      };
      if (body.data.state === "ready" && body.data.review) {
        setReviews((current) => ({
          ...current,
          [batchId]: { state: "ready", requestId, review: body.data.review },
        }));
        return;
      }
      if (body.data.state === "failed") {
        setReviews((current) => ({
          ...current,
          [batchId]: {
            state: "failed",
            requestId,
            message:
              body.data.message ??
              "JobSift could not verify this review batch. Refresh client state.",
          },
        }));
        return;
      }
      if (attempt >= 60) {
        setReviews((current) => ({
          ...current,
          [batchId]: {
            state: "failed",
            requestId,
            message: "Review verification did not finish. Try again from the current client state.",
          },
        }));
        return;
      }
      setReviews((current) => ({
        ...current,
        [batchId]: {
          ...current[batchId],
          state: body.data.state === "queued" ? "queued" : "in_progress",
          requestId,
        },
      }));
      const delay = attempt < 8 ? 1500 : 5000;
      reviewPollTimer.current = window.setTimeout(
        () => void pollReview(batchId, requestId, attempt + 1),
        delay,
      );
    } catch (error) {
      setReviews((current) => ({
        ...current,
        [batchId]: {
          state: "failed",
          requestId,
          message:
            error instanceof Error
              ? error.message
              : "Could not load authoritative review evidence.",
        },
      }));
    }
  }

  async function startReview(state: ProfileSnapshot) {
    if (!state.batch_id || !stateVerified) return;
    const batchId = state.batch_id;
    setReviews((current) => ({
      ...current,
      [batchId]: { state: "queued" },
    }));
    try {
      const response = await fetch("/api/control/review", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          profile_id: state.profile_id,
          profile_capability: state.control_capability ?? "",
          batch_id: batchId,
        }),
      });
      const body = (await readJson(response)) as {
        data?: { control_request_id?: unknown };
      };
      const requestId = body.data?.control_request_id;
      if (!validControlRequestId(requestId)) {
        throw new Error("JobSift could not correlate this review read.");
      }
      setReviews((current) => ({
        ...current,
        [batchId]: { state: "queued", requestId: requestId.toLowerCase() },
      }));
      await pollReview(batchId, requestId.toLowerCase());
    } catch (error) {
      setReviews((current) => ({
        ...current,
        [batchId]: {
          state: "failed",
          message:
            error instanceof Error
              ? error.message
              : "Could not start authoritative review.",
        },
      }));
    }
  }

  async function sendSelection(
    config: ManagedProfile,
    state: ProfileSnapshot,
    review: ReviewSnapshot,
  ) {
    if (!state.batch_id || review.batch_id !== state.batch_id) return;
    const removedOrdinals = removed[state.batch_id] ?? [];
    const kept = review.items.filter((item) => !removedOrdinals.includes(item.ordinal));
    if (!kept.length) {
      setMessageTone("error");
      setMessage("No jobs are selected. Use Discard batch if you want to send none.");
      return;
    }
    if (kept.some((item) => !item.release_ready)) {
      setMessageTone("error");
      setMessage(
        "One or more kept jobs are no longer safe to release. Remove those jobs or refresh the review evidence.",
      );
      return;
    }
    const label = `${config.client_name}'s Sheet`;
    if (
      !(await ask({title: "Send approved jobs?", description: `Send ${kept.length} job${kept.length === 1 ? "" : "s"} to ${label}? JobSift will re-check freshness, the daily limit, duplicates and Sheet readiness before writing.`, confirmLabel: `Send ${kept.length} ${kept.length === 1 ? "job" : "jobs"}`}))
    ) {
      return;
    }
    await mutate(
      {
        command: "client-control",
        operation: "release-selection",
        profile_id: state.profile_id,
        profile_capability: state.control_capability ?? "",
        daily_quota: String(state.daily_quota ?? 100),
        delivery_mode: state.delivery_mode ?? "review",
        timezone: "Africa/Lagos",
        batch_id: state.batch_id,
        removed_ordinals: removedOrdinals.join(","),
        expected_generation_id: review.generation_id,
      },
      {
        profileId: state.profile_id,
        expectedSent: kept.length,
        beforeDelivered: state.delivered_today ?? 0,
        clientName: config.client_name,
      },
    );
  }

  async function discardBatch(config: ManagedProfile, state: ProfileSnapshot) {
    if (!state.batch_id || state.recovery_required) return;
    if (
      !(await ask({title: "Discard this batch?", description: `All waiting jobs for ${config.client_name} will be removed from this unpublished batch. Nothing will be sent to the Sheet.`, confirmLabel: "Discard all jobs", tone: "danger"}))
    ) {
      return;
    }
    await mutate({
      command: "client-control",
      operation: "discard-batch",
      profile_id: state.profile_id,
      profile_capability: state.control_capability ?? "",
      daily_quota: String(state.daily_quota ?? 100),
      delivery_mode: state.delivery_mode ?? "review",
      timezone: "Africa/Lagos",
      batch_id: state.batch_id,
    });
  }

  if (surface === "clients") {
    const totalSent =
      stateVerified &&
      configured.length > 0 &&
      configured.every(({ state }) => typeof state?.delivered_today === "number")
        ? configured.reduce((sum, { state }) => sum + (state?.delivered_today ?? 0), 0)
        : null;
    const totalQuota =
      stateVerified &&
      configured.length > 0 &&
      configured.every(({ state }) => typeof state?.daily_quota === "number")
        ? configured.reduce((sum, { state }) => sum + (state?.daily_quota ?? 0), 0)
        : null;
    const totalWaiting =
      stateVerified &&
      configured.length > 0 &&
      configured.every(({ state }) => !state?.batch_id || typeof state.selected_count === "number")
        ? configured.reduce(
            (sum, { state }) =>
              sum + (state?.batch_id && state.delivery_mode === "review" ? state.selected_count ?? 0 : 0),
            0,
          )
        : null;
    const autoCount = stateVerified
      ? configured.filter(({ state }) => state?.delivery_mode === "auto").length
      : null;

    return (
      <div className="operator-workspace">
        {confirmationDialog}
        <div className="js-sheets-summary-wrap">
          <dl className="operator-driving-metrics js-sheets-metrics" aria-label="Sheets summary">
            <div>
              <dt><UiIcon name="send" size={12} /> Links counted in report</dt>
              <dd>{totalSent === null ? "—" : totalSent.toLocaleString()}{totalQuota !== null ? <span className="js-metric-denom">/{totalQuota.toLocaleString()}</span> : null}</dd>
            </div>
            <div>
              <dt><UiIcon name="clock" size={12} /> Jobs waiting</dt>
              <dd>{count(totalWaiting)}</dd>
            </div>
            <div>
              <dt><UiIcon name="bolt" size={12} /> Auto mode</dt>
              <dd>{count(autoCount)}</dd>
            </div>
          </dl>
          <p className="js-scope-note">
            {canonicalOnly ? "Full connected-Sheet totals are not verified." : targeted ? "One registration is confirmed below. Full connected-Sheet totals are not verified." :
              <>Daily cap totals across all {configured.length} connected sheet{configured.length === 1 ? "" : "s"} (including paused). Counted links include observed rows and delivered batches. Older Sheet history may not be included.</>}
          </p>
        </div>

        <div className="js-sheets-toolbar">
          <h2>Connected Sheets ({targeted || canonicalOnly ? "total unverified" : configured.length})</h2>
          <Link href="/clients/new" className="js-add-sheet-btn">
            <UiIcon name="plus" size={16} />
            <span>Add a sheet</span>
          </Link>
        </div>

        {status && !status.control_ready && !canonical && !targeted && !canonicalOnly ? (
          <div className="notice" role="status">
            Client controls are unavailable. {operatorMode ? <Link href="/settings#client-state-recovery">Check connection settings</Link> : <Link href="/operations">Check Search</Link>} before making changes.
          </div>
        ) : null}
        <OperatorFeedback error={statusError} message={message} messageTone={messageTone} onRetry={() => void loadStatus()} />
        <OperatorTraceNotice trace={latestSnapshot?.control_trace} existingMessage={message} />
        {!stateVerified && status ? (
          <div className="notice" role="status">
            {canonical ? "A stored client configuration is confirmed below. It is read-only; live actions require verified current client state."
              : targeted ? "A saved registration is confirmed below. This is historical evidence, not current delivery activity; live actions remain locked."
              : canonicalOnly ? "Read-only mode is active, but no confirmed client record is available. The full list and live controls are unverified."
              : awaitingFreshState ? "A previous command is awaiting confirmation. Actions remain locked until its result and current client state are verified."
              : "Current client state is not confirmed. Actions stay locked until it is verified."}
          </div>
        ) : null}

        {canonical ? (
          <section className="client-grid js-sheets-list" aria-label="Confirmed stored profile">
            <article className="client-card js-sheet-row">
              <div className="client-card-head">
                <div className="client-card-title">
                  <span className="js-sheet-dot" data-tone="amber" aria-hidden="true" />
                  <div style={{ minWidth: 0 }}>
                    <h3>{canonical.profile.client_name}</h3>
                    <p>{canonical.profile.destination_name}</p>
                  </div>
                </div>
                <span className="client-state paused">Read-only</span>
              </div>
              <p className="js-sheet-meta-line">Stored profile {canonical.profile.profile_status} · {canonical.profile.delivery_mode === "review" ? "Review first" : "Automatic preference"} · {canonical.profile.daily_quota} daily cap</p>
              <p className="metadata">This is a confirmed stored configuration, not confirmation that sourcing or delivery is running. Full client state and controls remain unverified.</p>
            </article>
          </section>
        ) : null}

        {targeted ? (
          <section className="client-grid js-sheets-list" aria-label="Confirmed paused registration">
            <article className="client-card js-sheet-row">
              <div className="client-card-head">
                <div className="client-card-title">
                  <span className="js-sheet-dot" data-tone="amber" aria-hidden="true" />
                  <div style={{ minWidth: 0 }}>
                    <h3>{targeted.profile.client_name}</h3>
                    <p>{targeted.profile.destination_name}</p>
                  </div>
                </div>
                <span className="client-state paused">{canonicalOnly ? "Read-only" : "Paused"}</span>
              </div>
              {canonicalOnly ? <p className="metadata">Separate historical registration, not the canonical client catalogue.</p> : null}
              <p className="js-sheet-meta-line">Registration confirmed · Paused at registration · Review first · 1 daily cap</p>
              <p className="metadata">{targeted.observed_at && !Number.isNaN(Date.parse(targeted.observed_at)) ? `Last verified registration: ${new Date(targeted.observed_at).toLocaleString()}. ` : ""}This proves the saved registration, not current delivery activity. The full client list and controls are still unverified.</p>
            </article>
          </section>
        ) : null}

        <section className="client-grid js-sheets-list" aria-label="JobSift clients">
          {configured.length ? (
            configured.map(({ config, state }) => {
              const waiting = !stateVerified || !state
                ? null
                : state.batch_id && state.delivery_mode === "review"
                  ? state.selected_count
                  : 0;
              const funnel = state?.client_funnel;
              const lastResult =
                funnel?.overall?.confirmed_matches_0_24h ??
                funnel?.overall?.other_rules_survived_0_24h;
              const quotaRatio =
                stateVerified &&
                typeof state?.delivered_today === "number" &&
                typeof state?.daily_quota === "number" &&
                state.daily_quota > 0
                  ? Math.min(100, Math.round((state.delivered_today / state.daily_quota) * 100))
                  : null;
              const dotTone =
                !stateVerified || state?.profile_status === "paused" || state?.sheet_status !== "ready"
                  ? "amber"
                  : waiting !== null && waiting > 0
                    ? "cyan"
                    : "emerald";
              const sheetStatusLabel = !stateVerified
                ? "Unverified"
                : state?.sheet_status === "ready"
                  ? "Sheet ready"
                  : state?.sheet_status === "disabled"
                    ? "Sheet disabled"
                    : "Sheet unknown";
              return (
                <article
                  className="client-card js-sheet-row"
                  id={clientAnchor(config)}
                  key={config.profile_id}
                >
                  <div className="client-card-head">
                    <div className="client-card-title">
                      <span className="js-sheet-dot" data-tone={dotTone} aria-hidden="true" />
                      <div style={{ minWidth: 0 }}>
                        <h3>{config.client_name}</h3>
                        <p>{config.destination_name}</p>
                      </div>
                    </div>
                    <span
                      className={
                        stateVerified && state?.profile_status === "active"
                          ? "client-state active"
                          : "client-state paused"
                      }
                    >
                      {!stateVerified ? "Not verified" : state?.profile_status === "active" ? "Active" : state?.profile_status === "paused" ? "Paused" : "State unavailable"}
                    </span>
                  </div>

                  {quotaRatio !== null ? (
                    <div className="js-meter-block" style={{ gap: 6 }}>
                      <div className="js-sheet-cap-row">
                        <span>{state?.delivery_mode === "auto" ? "Auto delivery" : "Review first"}</span>
                        <span className="js-sheet-cap-nums">{count(state?.delivered_today)} / {count(state?.daily_quota)} daily cap</span>
                      </div>
                      <div className="js-track">
                        <div className="js-fill" data-tone={state?.profile_status === "paused" ? "amber" : quotaRatio >= 90 ? "amber" : "emerald"} style={{ width: `${quotaRatio}%` }} />
                      </div>
                    </div>
                  ) : null}

                  <p className="js-sheet-meta-line">
                    <span><strong>{count(stateVerified ? state?.delivered_today : null)}</strong> counted in report</span>
                    <span aria-hidden="true">·</span>
                    <span><strong>{count(waiting)}</strong> waiting</span>
                    <span aria-hidden="true">·</span>
                    <span>{sheetStatusLabel}</span>
                  </p>

                  {state?.recovery_required ? (
                    <div className="error">
                      Sheet delivery needs safe recovery before another batch can be reviewed.
                    </div>
                  ) : null}
                  {state?.sheet_status && state.sheet_status !== "ready" ? (
                    <div className="notice">This client cannot receive new jobs until the Sheet is ready.</div>
                  ) : null}

                  <div className="client-actions js-sheet-actions">
                    {stateVerified && state?.recovery_required ? (
                      <Link className="client-primary-action" href={operatorMode ? "/dashboard#review-queue" : "/operations#review-queue"}>
                        <UiIcon name="shield" size={16} /> Check safe delivery recovery
                      </Link>
                    ) : stateVerified && state && state.sheet_status !== "ready" ? (
                      <button
                        className="client-primary-button"
                        type="button"
                        disabled={busy || !state}
                        onClick={() => state ? void clientAction(config, state, state.sheet_status === "disabled" ? "sheet-enable" : "sheet-check") : undefined}
                      >
                        <UiIcon name="sheet" size={16}/> {state?.sheet_status === "disabled" ? "Verify and re-enable Sheet" : "Check Google Sheet"}
                      </button>
                    ) : stateVerified && state?.profile_status === "paused" ? (
                      <button
                        className="client-primary-button"
                        type="button"
                        disabled={busy || !state}
                        onClick={() => state ? void clientAction(config, state, "resume") : undefined}
                      >
                        <UiIcon name="play" size={16}/> Resume deliveries
                      </button>
                    ) : waiting !== null && waiting > 0 ? (
                      <Link className="client-primary-action" href={`/review#${clientAnchor(config)}`}>
                        <UiIcon name="review" size={16}/> Review {waiting.toLocaleString()} job{waiting === 1 ? "" : "s"}
                      </Link>
                    ) : (
                      <span className="client-action-note">
                        <UiIcon name={waiting === null ? "clock" : "check"} size={15} /> {waiting === null ? "Awaiting verified update" : "No action needed"}
                      </span>
                    )}
                  </div>

                  <div className="js-sheet-disclosures">
                    <details className="client-card-details js-quiet-disclosure">
                      <summary>Delivery details</summary>
                      <div className="client-facts js-inline-facts">
                        <div><span>Delivery mode</span><strong>{!stateVerified ? "—" : state?.delivery_mode === "auto" ? "Automatic" : state?.delivery_mode === "review" ? "Review first" : "—"}</strong></div>
                        <div><span>Daily job limit</span><strong>{count(stateVerified ? state?.daily_quota : null)}</strong></div>
                        <div><span>Last matching result</span><strong>{!stateVerified || lastResult === undefined ? "Not verified" : `${lastResult.toLocaleString()} jobs`}</strong></div>
                      </div>
                    </details>
                    {operatorMode && state ? <details className="client-card-details js-client-settings js-quiet-disclosure">
                      <summary>Client settings</summary>
                      <form className="js-client-setting-form" onSubmit={event => { event.preventDefault(); void clientAction(config, state, "set-quota", String(new FormData(event.currentTarget).get("quota") ?? "")); }}>
                        <label>Daily job limit <input name="quota" type="number" min="1" max="2000" required key={`quota-${state.daily_quota}-${stateVerified}`} defaultValue={stateVerified && state.daily_quota !== null ? state.daily_quota : undefined} disabled={busy || !stateVerified || !status?.control_ready} /></label>
                        <button type="submit" className="secondary-action" disabled={busy || !stateVerified || !status?.control_ready}>Save limit</button>
                      </form>
                      <form className="js-client-setting-form" onSubmit={event => { event.preventDefault(); void clientAction(config, state, "set-mode", String(new FormData(event.currentTarget).get("mode") ?? "")); }}>
                        <label>Delivery mode <select name="mode" key={`mode-${state.delivery_mode}-${stateVerified}`} defaultValue={stateVerified && state.delivery_mode ? state.delivery_mode : ""} required disabled={busy || !stateVerified || !status?.control_ready}><option value="" disabled>Choose a mode</option><option value="review">Review first</option><option value="auto">Automatic</option></select></label>
                        <button type="submit" className="secondary-action" disabled={busy || !stateVerified || !status?.control_ready}>Save mode</button>
                      </form>
                      <form className="js-client-setting-form" onSubmit={event => { event.preventDefault(); void clientAction(config, state, "set-timezone", String(new FormData(event.currentTarget).get("timezone") ?? "")); }}>
                        <label>Set delivery timezone <input name="timezone" placeholder="Africa/Lagos" required disabled={busy || !stateVerified || !status?.control_ready} /></label>
                        <button type="submit" className="secondary-action" disabled={busy || !stateVerified || !status?.control_ready}>Save timezone</button>
                      </form>
                      <p className="metadata">Changes apply only to this client and need a confirmed update.</p>
                    </details> : null}
                    <details className="client-card-details client-more-actions js-quiet-disclosure">
                      <summary>More actions</summary>
                      <div className="client-extra-actions">
                        {state?.profile_status === "active" ? (
                          <button
                            type="button"
                            disabled={busy || !stateVerified}
                            onClick={() => state ? void clientAction(config, state, "pause") : undefined}
                          >
                            Pause deliveries
                          </button>
                        ) : null}
                        {operatorMode && state?.sheet_status === "ready" ? <button type="button" disabled={busy || !stateVerified || !status?.control_ready} onClick={() => void clientAction(config,state,"sheet-disable")}>Disable Sheet</button> : null}
                        {state?.sheet_status === "ready" ? (
                          <button
                            type="button"
                            disabled={busy || !stateVerified || !state}
                            onClick={() => state ? void clientAction(config, state, "sheet-check") : undefined}
                          >
                            Check Google Sheet
                          </button>
                        ) : null}
                        {state?.sheet_handle && stateVerified ? (
                          <a
                            href={`/api/control/sheet?handle=${encodeURIComponent(state.sheet_handle)}`}
                            target="_blank"
                            rel="noreferrer"
                          >
                            Open Google Sheet
                          </a>
                        ) : null}
                        <button
                          type="button"
                          disabled={busy || !stateVerified || !state || state.profile_status !== "active"}
                          onClick={() => state ? void clientAction(config, state, "run-now") : undefined}
                        >
                          Check current inventory
                        </button>
                      </div>
                    </details>
                  </div>
                </article>
              );
            })
          ) : (
            <div className="empty">
              <h3>{stateVerified ? "No clients added yet" : canonical || targeted ? "Other client records are not confirmed" : "Client details are not verified"}</h3>
              <p>{stateVerified ? "Add your first client to set up job delivery." : "Check your connection before assuming no clients exist."}</p>
              {stateVerified ? <Link href="/clients/new">Add your first client</Link> : operatorMode ? <Link href="/settings#client-state-recovery">Check client connection</Link> : null}
            </div>
          )}
        </section>

        <details className="client-extra-tools js-sheets-manual">
          <summary>Manual sourcing</summary>
          <div className="js-details-body" style={{ paddingTop: 12 }}>
            <p className="metadata">Only use this when needed. A sourcing run may consume Neon and GitHub Actions allowance.</p>
            <button
              type="button"
              className="secondary-action"
              disabled={busy || !status?.control_ready || !stateVerified}
              onClick={() => void findJobs()}
            >
              {busy ? "Starting…" : "Find jobs now"}
            </button>
          </div>
        </details>
      </div>
    );
  }

  return (
    <div className="operator-workspace">
      {confirmationDialog}
      <div className="js-review-topbar js-review-topbar-slim">
        <button type="button" className="secondary-action js-refresh-btn" disabled={busy} onClick={() => void loadStatus()}>
          <UiIcon name="refresh" size={16} />
          <span>Refresh</span>
        </button>
      </div>

      <OperatorFeedback error={statusError} message={message} messageTone={messageTone} onRetry={() => void loadStatus()} />
        <OperatorTraceNotice trace={latestSnapshot?.control_trace} existingMessage={message} />
      {!stateVerified && status ? (
        <div className="notice">
          Review actions are locked until JobSift verifies the latest client state.
        </div>
      ) : null}

      {showDeferredReview && stateVerified ? (
        <section aria-label="Needs Review" className="review-batches">
          <h3>Needs Review</h3>
          {configured.filter(({ state }) => state?.operator_managed && state.profile_status === "active").map(({ config, state }) => (
            <div key={config.profile_id}>
              <h4>{config.client_name}</h4>
              <DeferredReview profile={config.profile_id} capability={state?.control_capability ?? ""} />
            </div>
          ))}
        </section>
      ) : null}

      {pending.length ? (
        <div className="review-batches">
          {pending.map(({ config, state }) => {
            if (!state?.batch_id) return null;
            const batchId = state.batch_id;
            const load = reviews[batchId] ?? { state: "idle" as const };
            const review = load.review;
            const removedOrdinals = removed[batchId] ?? [];
            const keptCount = review
              ? review.items.filter((item) => !removedOrdinals.includes(item.ordinal)).length
              : 0;
            const keptUnsafe =
              review?.items.some(
                (item) =>
                  !removedOrdinals.includes(item.ordinal) && !item.release_ready,
              ) ?? true;
            return (
              <section
                className="review-batch"
                id={clientAnchor(config)}
                key={batchId}
                aria-labelledby={`review-${clientAnchor(config)}`}
              >
                <div className="review-batch-head">
                  <div>
                    <h3 id={`review-${clientAnchor(config)}`}>{config.client_name}</h3>
                    <p>
                      {state.selected_count?.toLocaleString() ?? "—"} job
                      {state.selected_count === 1 ? "" : "s"} waiting · {config.destination_name}
                    </p>
                  </div>
                  <Link className="operator-text-link js-back-link" href={`/clients#${clientAnchor(config)}`}><UiIcon name="arrow-left" size={15}/> Back to sheets</Link>
                </div>

                {state.recovery_required ? (
                  <OperatorNotice tone="error" title="Delivery needs safe recovery">
                    <p>The last Sheet write is uncertain. Sending again is locked to prevent duplicates.</p>
                    <Link href={operatorMode ? "/dashboard#review-queue" : "/operations#review-queue"}>Open safe recovery</Link>
                  </OperatorNotice>
                ) : load.state === "idle" ? (
                  <button
                    type="button"
                    disabled={!stateVerified}
                    onClick={() => void startReview(state)}
                  >
                    Load jobs to review
                  </button>
                ) : load.state === "queued" || load.state === "in_progress" ? (
                  <div className="review-loading">Checking the prepared jobs and current safety rules…</div>
                ) : load.state === "failed" ? (
                  <OperatorNotice tone="error" title="Couldn't load these jobs" onRetry={stateVerified ? () => void startReview(state) : undefined}>
                    <p>{load.message ?? "Review evidence could not be loaded."}</p>
                    <p>No jobs were sent.</p>
                  </OperatorNotice>
                ) : review ? (
                  <>
                    <div className="review-summary js-review-strip" aria-label="Review batch summary">
                      <div><strong>{review.selected_count.toLocaleString()}</strong><span>prepared</span></div>
                      <div><strong>{keptCount.toLocaleString()}</strong><span>kept</span></div>
                      <div><strong>{removedOrdinals.length.toLocaleString()}</strong><span>removed</span></div>
                      <div><strong>{review.freshness_limit_hours ? `${review.freshness_limit_hours}h` : "—"}</strong><span>max age</span></div>
                    </div>

                    {(() => {
                      const readyItems = review.items.filter((item) => item.release_ready);
                      const heldItems = review.items.filter((item) => !item.release_ready);
                      const readyCount = readyItems.length;
                      const heldCount = heldItems.length;
                      const visibleItems = review.items.filter((item) =>
                        reviewFilter === "ready"
                          ? item.release_ready
                          : reviewFilter === "held"
                            ? !item.release_ready
                            : true,
                      );
                      const remainingAllowance =
                        typeof state.daily_quota === "number" && typeof state.delivered_today === "number"
                          ? Math.max(0, state.daily_quota - state.delivered_today)
                          : null;

                      const renderReviewItem = (item: (typeof review.items)[number]) => {
                        const isRemoved = removedOrdinals.includes(item.ordinal);
                        const isCopied = item.application_link !== null && copiedUrl === item.application_link;
                        const hasHoldInfo = item.review_reasons.length > 0 || item.warnings.length > 0;
                        const isHeld = !item.release_ready;
                        const remoteLabel =
                          item.remote_status === "remote"
                            ? "Remote"
                            : item.remote_status === "hybrid"
                              ? "Hybrid"
                              : item.remote_status === "onsite"
                                ? "On-site"
                                : "Work mode unclear";
                        const locationMentionsRemote =
                          item.remote_status === "remote" &&
                          Boolean(item.location && /remote/i.test(item.location));
                        return (
                          <article
                            className={`review-job js-review-row${isHeld ? " is-held" : ""}${isRemoved ? " removed" : ""}`}
                            key={item.ordinal}
                          >
                            <div className="review-job-head">
                              <div className="review-job-title-block">
                                <h4>{item.title || "Untitled job"}</h4>
                                <p className="review-company">{item.company || "Unknown company"}</p>
                              </div>
                              <span className={`status ${item.decision}`}>
                                {humanDecision(item.decision)}
                              </span>
                            </div>

                            <div className="review-evidence">
                              <span>{postingAge(item)}</span>
                              <span>{item.source || "Unknown source"}</span>
                              {!locationMentionsRemote ? <span>{remoteLabel}</span> : null}
                              {item.location ? <span>{item.location}</span> : null}
                            </div>

                            {hasHoldInfo ? (
                              <div className="review-warning js-hold-panel" role="status">
                                <strong>Held from auto-delivery</strong>
                                {item.review_reasons.length ? (
                                  <ul>
                                    {item.review_reasons.map((reason) => (
                                      <li key={reason}>{reasonText(reason)}</li>
                                    ))}
                                  </ul>
                                ) : null}
                                {item.warnings.map((warning) => (
                                  <p key={warning}>{warning}</p>
                                ))}
                              </div>
                            ) : null}

                            {item.matched_reasons.length ? (
                              <div className={`review-why${isHeld ? " is-muted" : ""}`}>
                                <span className="js-why-label">Matched</span>
                                <span className="js-why-inline">
                                  {item.matched_reasons.map((reason) => (
                                    <span key={reason}>{reasonText(reason)}</span>
                                  ))}
                                </span>
                              </div>
                            ) : null}

                            <div className="review-job-actions-grid">
                              {item.application_link ? (
                                <>
                                  <ExternalLink
                                    href={item.application_link}
                                    className={isHeld ? "secondary-action js-held-link" : "secondary-action"}
                                  >
                                    Open job
                                  </ExternalLink>
                                  <button
                                    type="button"
                                    className={`secondary-action${isHeld ? " js-held-link" : ""}`}
                                    onClick={() => void copyJobLink(item.application_link!)}
                                  >
                                    <UiIcon name={isCopied ? "check" : "copy"} size={14} />
                                    <span>{isCopied ? "Copied" : "Copy link"}</span>
                                  </button>
                                </>
                              ) : null}
                              <button
                                type="button"
                                className={isRemoved ? "js-toggle-keep" : "secondary-action js-toggle-remove"}
                                aria-pressed={isRemoved}
                                onClick={() =>
                                  setRemoved((current) => {
                                    const values = new Set(current[batchId] ?? []);
                                    if (values.has(item.ordinal)) values.delete(item.ordinal);
                                    else values.add(item.ordinal);
                                    return { ...current, [batchId]: [...values].sort((a, b) => a - b) };
                                  })
                                }
                              >
                                {isRemoved ? "Keep" : "Remove"}
                              </button>
                            </div>
                            {isRemoved ? <div className="review-removed-label">Excluded — will not be sent</div> : null}
                          </article>
                        );
                      };

                      return (
                        <>
                          <div className="js-tab-strip js-tab-strip-3" role="group" aria-label="Filter review jobs">
                            <button
                              type="button"
                              className="js-tab-btn"
                              aria-pressed={reviewFilter === "all"}
                              onClick={() => setReviewFilter("all")}
                            >
                              All ({review.items.length})
                            </button>
                            <button
                              type="button"
                              className="js-tab-btn"
                              aria-pressed={reviewFilter === "ready"}
                              onClick={() => setReviewFilter("ready")}
                            >
                              Ready ({readyCount})
                            </button>
                            <button
                              type="button"
                              className="js-tab-btn"
                              aria-pressed={reviewFilter === "held"}
                              onClick={() => setReviewFilter("held")}
                            >
                              Held ({heldCount})
                            </button>
                          </div>

                          <div className="review-toolbar">
                            <button
                              type="button"
                              className="secondary-action js-exclude-held-btn"
                              disabled={heldCount === 0}
                              onClick={() =>
                                setRemoved((current) => ({
                                  ...current,
                                  [batchId]: review.items
                                    .filter((item) => !item.release_ready)
                                    .map((item) => item.ordinal),
                                }))
                              }
                            >
                              Exclude held jobs
                            </button>
                            <span>
                              Selection only — nothing is sent until you confirm below. Kept jobs are re-checked immediately before delivery.
                            </span>
                          </div>

                          <div className="review-list js-review-list">
                            {reviewFilter === "all" && readyCount > 0 && heldCount > 0 ? (
                              <>
                                <p className="js-review-group-label" data-tone="emerald">Ready to send ({readyCount})</p>
                                {readyItems.map(renderReviewItem)}
                                <p className="js-review-group-label" data-tone="amber">Held — needs inspection ({heldCount})</p>
                                {heldItems.map(renderReviewItem)}
                              </>
                            ) : visibleItems.length ? (
                              visibleItems.map(renderReviewItem)
                            ) : (
                              <p className="metadata">No jobs in this filter view.</p>
                            )}
                          </div>

                          <div className="review-send">
                            <div style={{ display: "flex", flexDirection: "column", gap: 2, width: "100%", marginBottom: 4 }}>
                              <span className="operator-eyebrow">AUTHORIZED DESTINATION</span>
                              <p className="metadata">
                                <strong>{config.destination_name}</strong>
                                {remainingAllowance !== null
                                  ? ` · ${remainingAllowance.toLocaleString()} remaining in today's allowance`
                                  : " · Remaining allowance unknown"}
                              </p>
                            </div>
                            {keptUnsafe ? (
                              <div className="notice" style={{ width: "100%" }}>
                                At least one kept job is no longer safe to release. Remove the warned
                                job before sending.
                              </div>
                            ) : null}
                            {state.profile_status !== "active" ? (
                              <div className="notice" style={{ width: "100%" }}>
                                This client is paused. Resume the client before sending reviewed jobs.
                              </div>
                            ) : state.sheet_status !== "ready" ? (
                              <div className="notice" style={{ width: "100%" }}>
                                The client Sheet is not ready. Fix the Sheet connection before sending.
                              </div>
                            ) : null}
                            <button
                              type="button"
                              disabled={
                                busy ||
                                !stateVerified ||
                                state.recovery_required ||
                                !keptCount ||
                                keptUnsafe ||
                                state.profile_status !== "active" ||
                                state.sheet_status !== "ready"
                              }
                              onClick={() => void sendSelection(config, state, review)}
                            >
                              Send {keptCount.toLocaleString()} job{keptCount === 1 ? "" : "s"} to {config.client_name}&apos;s Sheet
                            </button>
                            <button
                              type="button"
                              className="secondary-action"
                              disabled={busy || !stateVerified || state.recovery_required}
                              onClick={() => void discardBatch(config, state)}
                            >
                              Discard all
                            </button>
                          </div>
                        </>
                      );
                    })()}
                  </>
                ) : null}
              </section>
            );
          })}
        </div>
      ) : (
        <section className="empty">
          <h3>{stateVerified ? "Nothing needs your approval right now" : "JobSift cannot confirm review status yet"}</h3>
          <p>{stateVerified ? "When jobs are ready for your review, they'll appear here." : "The client update is incomplete. Check status again before taking action."}</p>
          <Link href="/operations" className="secondary-link">Back to Search</Link>
        </section>
      )}

      {stateVerified && configured.some(({ state }) => Boolean(state?.client_funnel)) ? (
        <details>
          <summary>Already delivered, rejected &amp; duplicates (reported counts)</summary>
          <div className="js-details-body" style={{ paddingTop: 12 }}>
            <p className="metadata">
              Individual past-delivery and rejected rows are not returned by the current review endpoint. These are the latest authoritative summary counts per client.
            </p>
            {configured.map(({ config, state }) => {
              const funnel = state?.client_funnel;
              if (!funnel) return null;
              return (
                <div key={config.profile_id} style={{ paddingTop: 8, borderTop: "1px solid var(--border)" }}>
                  <h4 style={{ fontSize: "0.875rem", marginBottom: 8 }}>{config.client_name}</h4>
                  <div className="operator-mini-grid">
                    <span>Previously delivered <strong>{count(funnel.delivery.previously_delivered_groups)}</strong></span>
                    <span>Duplicates collapsed <strong>{count(funnel.delivery.duplicate_postings_collapsed)}</strong></span>
                    <span>History suppressed <strong>{count(funnel.delivery.historically_suppressed_groups)}</strong></span>
                    <span>Rejected (retained) <strong>{count(funnel.overall.retained_rejected)}</strong></span>
                  </div>
                </div>
              );
            })}
          </div>
        </details>
      ) : null}
    </div>
  );
}
