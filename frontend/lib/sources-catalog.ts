export type SourceReadiness =
  | "not_reported"
  | "guarded_ramp"
  | "offline_gated"
  | "pending_authority"
  | "unresolved";

export type SourceEntry = {
  id: string;
  name: string;
  group: "index" | "ats_core" | "ats_optional";
  readiness: SourceReadiness;
  statusLabel: string;
  detail: string;
};

/**
 * Honest operational readiness catalog reflecting repository documentation
 * (`docs/ats-nine-offline-readiness.md`, `docs/free-job-indexes-p1.md`).
 *
 * The current `/api/control/status` endpoint does not expose per-provider
 * live status, cooldown reset timestamps, or provider query balances.
 * Never display these entries as live "Active" unless a future backend
 * telemetry contract reports authoritative runtime state.
 */
export const DISCOVERY_INDEXES: SourceEntry[] = [
  {
    id: "headcount-labs",
    name: "Headcount Labs",
    group: "index",
    readiness: "pending_authority",
    statusLabel: "Pending telemetry",
    detail: "First job index. Per-provider live status and quota balance are not returned by this view yet.",
  },
  {
    id: "pegel",
    name: "Pegel",
    group: "index",
    readiness: "offline_gated",
    statusLabel: "Offline / gated",
    detail: "Free index integration in fixture stage; live operation remains off pending rate and egress authority.",
  },
  {
    id: "yubhub",
    name: "YubHub",
    group: "index",
    readiness: "offline_gated",
    statusLabel: "Offline / gated",
    detail: "Requires versioned shared-quota migration before any live requests are admitted.",
  },
  {
    id: "jeh",
    name: "JEH",
    group: "index",
    readiness: "unresolved",
    statusLabel: "Unresolved",
    detail: "Feed reservation and source-terms verification remain open; live requests stay disabled.",
  },
];

export const ATS_PROVIDERS: SourceEntry[] = [
  {
    id: "greenhouse",
    name: "Greenhouse",
    group: "ats_core",
    readiness: "not_reported",
    statusLabel: "Not reported",
    detail: "Core ATS verifier. Individual run status and yield are not exposed by the current status payload.",
  },
  {
    id: "ashby",
    name: "Ashby",
    group: "ats_core",
    readiness: "not_reported",
    statusLabel: "Not reported",
    detail: "Core ATS verifier. Individual run status and cooldown timing are not exposed here yet.",
  },
  {
    id: "lever",
    name: "Lever",
    group: "ats_core",
    readiness: "not_reported",
    statusLabel: "Not reported",
    detail: "Core ATS verifier. Low yield on a single run does not mean the provider is unhealthy.",
  },
  {
    id: "smartrecruiters",
    name: "SmartRecruiters",
    group: "ats_core",
    readiness: "not_reported",
    statusLabel: "Not reported",
    detail: "Supported ATS verifier. Runtime health is not itemized in the current control status response.",
  },
  {
    id: "workday",
    name: "Workday",
    group: "ats_core",
    readiness: "guarded_ramp",
    statusLabel: "Guarded ramp",
    detail: "Excluded from bonus yield slots; uses a separate conservative target ramp.",
  },
  {
    id: "workable",
    name: "Workable",
    group: "ats_optional",
    readiness: "offline_gated",
    statusLabel: "Offline / gated",
    detail: "Bounded collector ready offline; publication fence stays closed pending immutable vacancy date proof.",
  },
  {
    id: "personio",
    name: "Personio",
    group: "ats_optional",
    readiness: "offline_gated",
    statusLabel: "Offline / gated",
    detail: "XML review built offline; pending employer evidence of original posting across copies.",
  },
  {
    id: "teamtailor",
    name: "Teamtailor",
    group: "ats_optional",
    readiness: "offline_gated",
    statusLabel: "Offline / gated",
    detail: "RSS review built offline; edited copies under new IDs remain held.",
  },
  {
    id: "recruitee",
    name: "Recruitee",
    group: "ats_optional",
    readiness: "offline_gated",
    statusLabel: "Offline / gated",
    detail: "Fixture XML reviewer only; feed-entry date is not accepted as original vacancy age.",
  },
  {
    id: "pinpoint",
    name: "Pinpoint",
    group: "ats_optional",
    readiness: "offline_gated",
    statusLabel: "Offline / gated",
    detail: "Fail-closed collector offline; reopening mutates public dates so parent history is required.",
  },
  {
    id: "breezy-hr",
    name: "Breezy HR",
    group: "ats_optional",
    readiness: "offline_gated",
    statusLabel: "Offline / gated",
    detail: "Mock HTTP tested offline; awaiting verified first vacancy date after reactivation or copy.",
  },
  {
    id: "gem",
    name: "Gem",
    group: "ats_optional",
    readiness: "offline_gated",
    statusLabel: "Offline / gated",
    detail: "Offline replay verified; public first-published date applies to a post, not necessarily parent vacancy.",
  },
];

export const NEON_MONTHLY_ALLOWANCE_GB = 5;
export const NEON_MONTHLY_CEILING_GB = 4;
export const NEON_MONTHLY_RESERVE_GB = 1;

export const REQUIRED_BACKEND_CONTRACTS = [
  "Per-provider runtime state (active / paused / cooldown / blocked / pending authority) with real recovery timestamps.",
  "Authoritative monthly Neon transfer bytes used, remaining headroom, measurement timestamp, and reset date.",
  "Per-provider query and record quota usage/limits across shared discovery indexes.",
  "Exact run-level counts separating raw finds, verified eligible, rejected, and duplicate links.",
  "Client region tags (US / Europe / Both) and last confirmed Sheet write timestamp in the operator snapshot.",
  "Individual already-delivered and duplicate-suppressed record lists for Review history tabs.",
] as const;
