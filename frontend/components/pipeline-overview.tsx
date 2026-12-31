import { UiIcon } from "@/components/ui-icon";
import {
  ATS_PROVIDERS,
  DISCOVERY_INDEXES,
  NEON_MONTHLY_ALLOWANCE_GB,
  NEON_MONTHLY_CEILING_GB,
  NEON_MONTHLY_RESERVE_GB,
  REQUIRED_BACKEND_CONTRACTS,
  type SourceEntry,
} from "@/lib/sources-catalog";

export type StageTone = "emerald" | "cyan" | "amber" | "crimson" | "neutral";

export type PipelineStage = {
  key: "discover" | "verify" | "deliver";
  label: string;
  state: string;
  tone: StageTone;
};

export function PipelineStrip({ stages }: { stages: PipelineStage[] }) {
  return (
    <div className="js-pipeline" aria-label="JobSift sourcing pipeline">
      {stages.map((stage, index) => (
        <div className="js-stage" data-tone={stage.tone} key={stage.key}>
          <div className="js-stage-head">
            <span className="js-stage-dot" aria-hidden="true" />
            <span>
              {index + 1}. {stage.label}
            </span>
          </div>
          <span className="js-stage-state">{stage.state}</span>
        </div>
      ))}
    </div>
  );
}

function sourceDotTone(readiness: SourceEntry["readiness"]): StageTone {
  if (readiness === "guarded_ramp" || readiness === "pending_authority") return "amber";
  if (readiness === "unresolved") return "crimson";
  return "neutral";
}

function SourceTile({ entry }: { entry: SourceEntry }) {
  return (
    <div className="js-source-tile" data-state={entry.readiness} title={entry.detail}>
      <div className="js-source-tile-top">
        <span className="js-source-name">{entry.name}</span>
        <span className="js-source-dot" data-tone={sourceDotTone(entry.readiness)} aria-hidden="true" />
      </div>
      <span className="js-source-state">{entry.statusLabel}</span>
    </div>
  );
}

export function SourceCoveragePanel({
  inventoryState,
}: {
  inventoryState: string | null;
}) {
  const coreAts = ATS_PROVIDERS.filter((item) => item.group === "ats_core");
  const optionalAts = ATS_PROVIDERS.filter((item) => item.group === "ats_optional");
  const gatedCount =
    DISCOVERY_INDEXES.filter((e) => e.readiness === "offline_gated" || e.readiness === "unresolved").length +
    optionalAts.length;
  return (
    <details className="js-source-disclosure">
      <summary>
        <span className="js-summary-stack">
          <span className="js-summary-title">
            <UiIcon name="globe" size={16} />
            <span>Sources &amp; readiness</span>
          </span>
          <span className="js-summary-meta">4 indexes · 12 ATSs · {gatedCount} offline/gated</span>
        </span>
      </summary>
      <div className="js-details-body">
        <p className="metadata" style={{ paddingTop: 12 }}>
          Sourcing workflow:{" "}
          <strong>
            {inventoryState === "active"
              ? "Schedule enabled"
              : inventoryState === "unavailable" || !inventoryState
                ? "Unknown"
                : inventoryState.replaceAll("_", " ")}
          </strong>
          . Per-provider status and cooldown recovery times are not yet reported individually. A low-yield run does not mean a provider is broken.
        </p>

        <p className="js-source-group-label">Discovery indexes ({DISCOVERY_INDEXES.length})</p>
        <div className="js-source-grid">
          {DISCOVERY_INDEXES.map((entry) => (
            <SourceTile key={entry.id} entry={entry} />
          ))}
        </div>

        <p className="js-source-group-label">Core ATS verifiers ({coreAts.length})</p>
        <div className="js-source-grid">
          {coreAts.map((entry) => (
            <SourceTile key={entry.id} entry={entry} />
          ))}
        </div>

        <p className="js-source-group-label">Optional ATS verifiers ({optionalAts.length})</p>
        <div className="js-source-grid">
          {optionalAts.map((entry) => (
            <SourceTile key={entry.id} entry={entry} />
          ))}
        </div>
      </div>
    </details>
  );
}

export function HeroDailyProgress({
  deliveredToday,
  dailyTarget,
  scopeLabel,
}: {
  deliveredToday: number | null;
  dailyTarget: number | null;
  scopeLabel: string;
}) {
  const ratio =
    deliveredToday !== null && dailyTarget !== null && dailyTarget > 0
      ? Math.round((deliveredToday / dailyTarget) * 100)
      : null;

  return (
    <div className="js-hero-progress">
      <div className="js-hero-progress-head">
        <span className="js-hero-progress-label">Reported cap usage · {scopeLabel}</span>
        <span className="js-hero-progress-val">
          {deliveredToday === null ? "—" : deliveredToday.toLocaleString()}
          <span> / {dailyTarget === null ? "—" : dailyTarget.toLocaleString()}</span>
        </span>
      </div>
      <div
        className="js-track"
        role="progressbar"
        aria-valuemin={0}
        aria-valuemax={dailyTarget !== null && dailyTarget > 0 ? dailyTarget : 100}
        aria-valuenow={deliveredToday !== null && dailyTarget !== null && dailyTarget > 0 ? Math.min(deliveredToday, dailyTarget) : undefined}
        aria-valuetext={ratio === null ? "Reported cap usage unknown" : `${deliveredToday} links counted toward a cap of ${dailyTarget}`}
        aria-label="Reported cap usage"
      >
        <div
          className="js-fill"
          data-tone={ratio !== null && ratio >= 90 ? "amber" : "emerald"}
          style={{ width: `${Math.min(100, ratio ?? 0)}%` }}
        />
      </div>
    </div>
  );
}

export function BudgetGuardrailsPanel({
  deliveredToday,
  dailyTarget,
  observedAt,
  scopeLabel = "reported sheets",
}: {
  deliveredToday: number | null;
  dailyTarget: number | null;
  observedAt: string | null;
  scopeLabel?: string;
}) {
  const ratio =
    deliveredToday !== null && dailyTarget !== null && dailyTarget > 0
      ? Math.round((deliveredToday / dailyTarget) * 100)
      : null;

  return (
    <section className="js-rail-section" aria-label="Budget and delivery guardrails">
      <div className="js-meter-block">
        <div className="js-meter-head">
          <div style={{ display: "flex", flexDirection: "column", gap: 2 }}>
            <span className="operator-eyebrow">Daily limit</span>
            <h3 className="js-rail-title">Links counted in report</h3>
          </div>
          <div className="js-meter-val">
            {deliveredToday === null ? "—" : deliveredToday.toLocaleString()}
            <span> / {dailyTarget === null ? "—" : dailyTarget.toLocaleString()}</span>
          </div>
        </div>
        <div
          className="js-track"
          role="progressbar"
          aria-valuemin={0}
          aria-valuemax={dailyTarget !== null && dailyTarget > 0 ? dailyTarget : 100}
          aria-valuenow={deliveredToday !== null && dailyTarget !== null && dailyTarget > 0 ? Math.min(deliveredToday, dailyTarget) : undefined}
          aria-valuetext={ratio === null ? "Reported cap usage unknown" : `${deliveredToday} links counted toward a cap of ${dailyTarget}`}
          aria-label="Reported cap usage"
        >
          <div
            className="js-fill"
            data-tone={ratio !== null && ratio >= 90 ? "amber" : "emerald"}
            style={{ width: `${Math.min(100, ratio ?? 0)}%` }}
          />
        </div>
        <p className="metadata">
          {ratio === null
            ? "Reported cap usage unavailable. A dash means unknown, not zero."
            : `${ratio}% of daily cap in the latest report (${scopeLabel}). Includes observed rows and delivered batches; older Sheet history may not be included.`}
        </p>
      </div>

      <ul className="js-list js-budget-list">
        <li className="js-row">
          <div className="js-row-main">
            <span className="js-row-title">Per-Sheet allowance</span>
            <span className="js-row-sub">Isolated per client; verified before write</span>
          </div>
          <span className="js-pill" data-tone="emerald">
            <span className="js-pill-dot" aria-hidden="true" />
            Protected
          </span>
        </li>
        <li className="js-row">
          <div className="js-row-main">
            <span className="js-row-title">Monthly Neon transfer</span>
            <span className="js-row-sub">
              {NEON_MONTHLY_CEILING_GB.toFixed(1)} GB ceiling · {NEON_MONTHLY_RESERVE_GB.toFixed(1)} GB reserve of {NEON_MONTHLY_ALLOWANCE_GB} GB · not live-measured here
            </span>
          </div>
          <span className="js-pill">
            <span className="js-pill-dot" aria-hidden="true" />
            Unknown
          </span>
        </li>
        <li className="js-row">
          <div className="js-row-main">
            <span className="js-row-title">External provider limits</span>
            <span className="js-row-sub">Shared index query &amp; record quotas</span>
          </div>
          <span className="js-pill">
            <span className="js-pill-dot" aria-hidden="true" />
            Unknown
          </span>
        </li>
      </ul>

      <p className="metadata" style={{ marginTop: 10 }}>
        Repeated searches reuse shared inventory and delivery history rather than re-crawling per client.
        {observedAt && !Number.isNaN(Date.parse(observedAt))
          ? ` Last report: ${new Date(observedAt).toLocaleString()}.`
          : ""}
      </p>

      <details className="js-hairline-disclosure">
        <summary>Backend telemetry gaps</summary>
        <div className="js-hairline-disclosure-body">
          <p className="metadata">
            Honest unknown/gated states stay visible until the backend exposes:
          </p>
          <ul className="js-gap-list">
            {REQUIRED_BACKEND_CONTRACTS.map((item) => (
              <li key={item}>{item}</li>
            ))}
          </ul>
        </div>
      </details>
    </section>
  );
}
