import type { ReactNode } from "react";
import { UiIcon } from "@/components/ui-icon";
import { ExternalLink } from "@/components/external-link";
import { controlTraceMessage, readControlTrace } from "@/lib/operator-response";

export type FeedbackTone = "error" | "warning" | "success" | "info";

export function OperatorNotice({
  tone,
  title,
  children,
  onRetry,
  retryLabel = "Try again",
  className = "",
}: {
  tone: FeedbackTone;
  title: string;
  children?: ReactNode;
  onRetry?: () => void;
  retryLabel?: string;
  className?: string;
}) {
  const icon = tone === "error" || tone === "warning"
    ? "alert"
    : tone === "success"
      ? "check"
      : "info";
  return (
    <div
      className={"operator-notice " + className}
      data-tone={tone}
      role={tone === "error" ? "alert" : "status"}
    >
      <span className="operator-notice-icon"><UiIcon name={icon} size={21} /></span>
      <div className="operator-notice-body">
        <strong>{title}</strong>
        {children ? <div className="operator-notice-detail">{children}</div> : null}
        {onRetry ? (
          <button type="button" className="operator-notice-retry" onClick={onRetry}>
            <UiIcon name="refresh" size={16} /> {retryLabel}
          </button>
        ) : null}
      </div>
    </div>
  );
}

export function OperatorFeedback({
  error,
  message,
  messageTone = "info",
  onRetry,
}: {
  error?: string;
  message?: string;
  messageTone?: FeedbackTone;
  onRetry?: () => void;
}) {
  const heading =
    messageTone === "error"
      ? "Action couldn't be completed"
      : messageTone === "warning"
        ? "Check before continuing"
        : messageTone === "success"
          ? "Confirmed by JobSift"
          : "Working on it";
  return (
    <div className="operator-feedback-stack" aria-live="polite">
      {error ? (
        <OperatorNotice tone="error" title="Couldn't refresh JobSift" onRetry={onRetry}>
          <p>{error}</p>
          <p>This status check has not changed your delivery settings.</p>
        </OperatorNotice>
      ) : null}
      {message ? (
        <OperatorNotice tone={messageTone} title={heading}>
          <p>{message}</p>
          {messageTone === "info" ? <p>Wait for confirmation before starting another action.</p> : null}
        </OperatorNotice>
      ) : null}
    </div>
  );
}


export function OperatorTraceNotice({ trace, existingMessage }: { trace: unknown; existingMessage?: string }) {
  const exact = readControlTrace(trace);
  if (!exact) return null;
  return (
    <p className="metadata">
      {controlTraceMessage(exact) !== existingMessage ? controlTraceMessage(exact) + " " : null}
      <ExternalLink href={exact.url}>Run #{exact.run_number} (attempt {exact.run_attempt})</ExternalLink>.
    </p>
  );
}
