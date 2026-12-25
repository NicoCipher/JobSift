import { UiIcon } from "@/components/ui-icon";
import {
  ATS_PROVIDERS,
  DISCOVERY_INDEXES,
  NEON_MONTHLY_CEILING_GB,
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

function SourceTile({ entry }: { entry: SourceEntry }) {
  return (
    <div className="js-source-tile" data-state={entry.readiness} title={entry.detail}>
      <div className="js-source-tile-top">
        <span className="js-source-name">{entry.name}</span>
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
  return (
    <details className="js-source-disclosure">
      <summary>
        <span style={{ display: "inline-flex", alignItems: "center", gap: 8 }}>
          <UiIcon name="globe" size={16} />
          <span>Sources &amp; readiness (4 indexes · 12 ATSs)</span>
        </span>
      </summary>
      <div className="js-details-body">
        <p className="metadata" style={{ paddingTop: 12 }}>
          Sourcing workflow state:{" "}
          <strong>
            {inventoryState === "active"
              ? "Schedule enabled"
              : inventoryState === "unavailable" || !inventoryState
                ? "Unknown"
                : inventoryState.replaceAll("_", " ")}
          </strong>
          . Per-provider live status and cooldown reset times are not reported by the current status endpoint, so unverified providers are never marked active. A low-yield run does not mean a provider is broken.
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

export function BudgetGuardrailsPanel({
  deliveredToday,
  dailyTarget,
  observedAt,
}: {
  deliveredToday: number | null;
  dailyTarget: number | null;
  observedAt: string | null;
}) {
  const ratio =
    deliveredToday !== null && dailyTarget !== null && dailyTarget > 0
      ? Math.min(100, Math.round((deliveredToday / dailyTarget) * 100))
      : null;

  return (
    <section className="js-card" aria-label="Budget and delivery guardrails">
      <div className="js-meter-block">
        <div className="js-meter-head">
          <div style={{ display: "flex", flexDirection: "column", gap: 2 }}>
            <span className="operator-eyebrow">DAILY GOAL</span>
            <h3 style={{ fontSize: "0.9375rem", fontWeight: 650 }}>Delivered today</h3>
          </div>
          <div className="js-meter-val">
            {deliveredToday === null ? "—" : deliveredToday.toLocaleString()}
            <span> / {dailyTarget === null ? "—" : dailyTarget.toLocaleString()}</span>
          </div>
        </div>
        <div className="js-track" role="progressbar" aria-valuemin={0} aria-valuemax={dailyTarget ?? 100} aria-valuenow={deliveredToday ?? 0} aria-label="Daily delivered links">
          <div
            className="js-fill"
            data-tone={ratio !== null && ratio >= 90 ? "amber" : "emerald"}
            style={{ width: `${ratio ?? 0}%` }}
          />
        </div>
        <p className="metadata">
          {ratio === null
            ? "Verified delivery total is not available yet. A dash means unknown, not zero."
            : `${ratio}% of combined daily allowance confirmed delivered.`}
        </p>
      </div>

      <ul className="js-list" style={{ marginTop: 12 }}>
        <li className="js-row">
          <div className="js-row-main">
            <span className="js-row-title">Per-Sheet allowance</span>
            <span className="js-row-sub">Isolated per client; checked before every write</span>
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
              Target ceiling {NEON_MONTHLY_CEILING_GB} GB · live usage not enforced by this UI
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
            <span className="js-row-sub">Shared index query &amp; record balances</span>
          </div>
          <span className="js-pill">
            <span className="js-pill-dot" aria-hidden="true" />
            Unknown
          </span>
        </li>
      </ul>

      <p className="metadata" style={{ marginTop: 12 }}>
        Repeated searches reuse shared inventory and delivery history instead of re-crawling per client.
        {observedAt && !Number.isNaN(Date.parse(observedAt))
          ? ` Last report: ${new Date(observedAt).toLocaleString()}.`
          : ""}
      </p>

      <details style={{ marginTop: 12, borderRadius: "var(--r-md)" }}>
        <summary>Backend telemetry gaps</summary>
        <div className="js-details-body" style={{ paddingTop: 10 }}>
          <p className="metadata">
            This frontend shows honest unknown/gated states until the backend exposes:
          </p>
          <ul style={{ margin: 0, paddingLeft: 18, fontSize: "0.75rem", color: "var(--muted)", display: "flex", flexDirection: "column", gap: 4 }}>
            {REQUIRED_BACKEND_CONTRACTS.map((item) => (
              <li key={item}>{item}</li>
            ))}
          </ul>
        </div>
      </details>
    </section>
  );
}
