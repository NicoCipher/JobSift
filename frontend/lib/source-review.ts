import { createHash } from "node:crypto";
import { decryptProvisioningPayload } from "./provisioning-crypto";

export const SEALED_REVIEW_MARKER = "JOBSIFT_SOURCE_REVIEW_SEALED=";
export const REVIEW_WINDOW_MS = 72 * 60 * 60 * 1000;
export const MAX_SNAPSHOT_ITEMS = 2000;

export const AGREED_PROVIDERS = [
  "greenhouse",
  "ashby",
  "lever",
  "smartrecruiters",
  "workday",
  "workable",
  "personio",
  "teamtailor",
  "recruitee",
  "pinpoint",
  "breezy",
  "gem",
] as const;

export type AgreedProvider = (typeof AGREED_PROVIDERS)[number];

const PROVIDER_SET = new Set<string>(AGREED_PROVIDERS);

export const PROVIDER_LABELS: Record<AgreedProvider, string> = {
  greenhouse: "Greenhouse",
  ashby: "Ashby",
  lever: "Lever",
  smartrecruiters: "SmartRecruiters",
  workday: "Workday",
  workable: "Workable",
  personio: "Personio",
  teamtailor: "Teamtailor",
  recruitee: "Recruitee",
  pinpoint: "Pinpoint",
  breezy: "Breezy HR",
  gem: "Gem",
};

export type SourceReviewLead = {
  id: string;
  provider: AgreedProvider;
  board: string | null;
  title: string;
  url: string;
  posting_signal: string | null;
  first_seen_at: string;
  last_seen_at: string;
  review_reason: string;
  seen_count?: number;
  expired: boolean;
  delivery_disposition: "unverified_review_only";
  delivery_eligible: false;
  first_publication_verified: false;
  status: "needs_review";
};

export type SourceReviewSnapshot = {
  version: 1;
  mode: string;
  observed_at: string;
  review_only: true;
  links_published: 0;
  provider_statuses: Record<string, string>;
  items: SourceReviewLead[];
};

export type SourceReviewStorageMode = "durable_private_store" | "transient_sealed_logs";

export type SourceReviewPayload = {
  storage_mode: SourceReviewStorageMode;
  history_complete: boolean;
  observed_at: string | null;
  runs_recorded: number;
  total: number;
  active_count: number;
  expired_count: number;
  provider_statuses: Record<string, string>;
  items: SourceReviewLead[];
  delivery_eligible: false;
};

const TEAMTAILOR_ID = /^\/jobs\/([1-9][0-9]{0,19})-[a-z0-9][a-z0-9-]{0,220}\/?$/;
const PERSONIO_ID = /^\/job\/([1-9][0-9]{0,19})\/?$/;
const BREEZY_ID = /^\/p\/([a-f0-9]{10,32})(?:-[a-z0-9][a-z0-9-]{0,159})?\/?$/;
const PINPOINT_ID = /^\/en\/postings\/([a-f0-9-]{36})\/?$/;
const RECRUITEE_SLUG = /^(?:\/l\/[a-z]{2}(?:-[a-zA-Z]{2})?)?\/o\/([a-z0-9][a-z0-9-]{0,249})\/?$/;
const WORKABLE_CODE = /^(?:\/[^/]+)?\/j\/([A-Za-z0-9]{4,32})(?:\/apply)?\/?$/;
const GEM_POST = /^\/([A-Za-z0-9][A-Za-z0-9_-]{0,127})\/([A-Za-z0-9_-]{1,200})\/?$/;
const WORKDAY_HOST = /^([a-z0-9][a-z0-9-]*)\.wd\d+\.myworkdayjobs\.com$/;
const LOCALE = /^[a-z]{2}(?:-[a-z]{2})?$/;
const WORKDAY_JOB_ID = /^[A-Za-z0-9][A-Za-z0-9.-]{0,99}$/;
const BOARD_TOKEN = /^[A-Za-z0-9][A-Za-z0-9._-]{0,199}$/;
const UUID_VALUE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const CONTROL_OR_SPACE = /[\x00-\x20\x7f\\]/;

function cleanUrl(value: unknown): string | null {
  if (typeof value !== "string" || value.length < 1 || value.length > 2000) return null;
  if (!/^[\x21-\x7e]+$/.test(value) || CONTROL_OR_SPACE.test(value)) return null;
  let parsed: URL;
  try {
    parsed = new URL(value);
  } catch {
    return null;
  }
  if (
    parsed.protocol !== "https:" ||
    !parsed.hostname ||
    parsed.username ||
    parsed.password ||
    (parsed.port && parsed.port !== "443") ||
    parsed.hash
  ) {
    return null;
  }
  parsed.hostname = parsed.hostname.toLowerCase();
  parsed.port = "";
  return parsed.toString();
}

function parseInstant(value: unknown): number | null {
  if (typeof value !== "string" || !value.trim()) return null;
  const text = value.trim();
  if (!/(?:Z|[+-]\d{2}:\d{2})$/.test(text)) return null;
  const parsed = Date.parse(text);
  return Number.isFinite(parsed) ? parsed : null;
}

function cleanText(value: unknown, maxLen: number): string | null {
  if (typeof value !== "string") return null;
  const text = value.replace(/\s+/g, " ").trim();
  return text.length > 0 && text.length <= maxLen ? text : null;
}

function pathParts(pathname: string): string[] {
  return pathname
    .split("/")
    .filter(Boolean)
    .map((part) => {
      try {
        return decodeURIComponent(part);
      } catch {
        return part;
      }
    });
}

export function canonicalLeadKey(provider: AgreedProvider, url: string): string {
  const parsed = new URL(url);
  const host = parsed.hostname.toLowerCase();
  const path = parsed.pathname;
  const parts = pathParts(path);

  if (
    provider === "greenhouse" &&
    (host === "job-boards.greenhouse.io" || host === "job-boards.eu.greenhouse.io") &&
    parts.length >= 3 &&
    parts[1] === "jobs" &&
    BOARD_TOKEN.test(parts[0]) &&
    parts[2]
  ) {
    return `greenhouse:${parts[0].toLowerCase()}:${parts[2]}`;
  }
  if (
    provider === "ashby" &&
    host === "jobs.ashbyhq.com" &&
    (parts.length === 2 || (parts.length === 3 && parts[2] === "application")) &&
    BOARD_TOKEN.test(parts[0]) &&
    UUID_VALUE.test(parts[1])
  ) {
    return `ashby:${parts[0].toLowerCase()}:${parts[1]}`;
  }
  if (
    provider === "lever" &&
    (host === "jobs.lever.co" || host === "jobs.eu.lever.co") &&
    (parts.length === 2 || (parts.length === 3 && parts[2] === "apply")) &&
    parts[0] &&
    UUID_VALUE.test(parts[1])
  ) {
    const instance = host === "jobs.lever.co" ? "global" : "eu";
    return `lever:${instance}:${parts[0].toLowerCase()}:${parts[1]}`;
  }
  if (
    provider === "smartrecruiters" &&
    host === "jobs.smartrecruiters.com" &&
    (parts.length === 2 || (parts.length === 3 && parts[2] === "apply")) &&
    BOARD_TOKEN.test(parts[0])
  ) {
    const postingId = parts[1].split("-", 1)[0];
    if (/^[0-9]+$/.test(postingId)) {
      return `smartrecruiters:${parts[0].toLowerCase()}:${postingId}`;
    }
  }
  if (provider === "workday") {
    const wd = WORKDAY_HOST.exec(host);
    if (wd) {
      const offset = parts.length && LOCALE.test(parts[0].toLowerCase()) ? 1 : 0;
      if (parts.length >= offset + 4 && parts[offset] && parts[offset + 1] === "job") {
        const external = parts[parts.length - 1] === "apply" ? parts[parts.length - 2] : parts[parts.length - 1];
        const idx = external.lastIndexOf("_");
        if (idx > 0) {
          const id = external.slice(idx + 1);
          if (WORKDAY_JOB_ID.test(id)) {
            return `workday:${host}:${wd[1]}:${parts[offset].toLowerCase()}:${id}`;
          }
        }
      }
    }
  }

  let match: RegExpExecArray | null = null;
  if (provider === "teamtailor" && (match = TEAMTAILOR_ID.exec(path))) {
    return `teamtailor:${host}:${match[1]}`;
  }
  if (provider === "personio" && (match = PERSONIO_ID.exec(path))) {
    return `personio:${host}:${match[1]}`;
  }
  if (provider === "breezy" && (match = BREEZY_ID.exec(path))) {
    return `breezy:${host}:${match[1]}`;
  }
  if (provider === "pinpoint" && (match = PINPOINT_ID.exec(path))) {
    return `pinpoint:${host}:${match[1]}`;
  }
  if (provider === "recruitee" && (match = RECRUITEE_SLUG.exec(path))) {
    return `recruitee:${host}:${match[1]}`;
  }
  if (provider === "workable" && (match = WORKABLE_CODE.exec(path))) {
    return `workable:${host}:${match[1].toUpperCase()}`;
  }
  if (provider === "gem" && host === "jobs.gem.com" && (match = GEM_POST.exec(path))) {
    return `gem:${match[1].toLowerCase()}:${match[2]}`;
  }

  const normalized = `https://${host}${path.replace(/\/$/, "")}`;
  const digest = createHash("sha256").update(normalized, "utf8").digest("hex").slice(0, 24);
  return `${provider}:${host}:${digest}`;
}

function isLeadExpired(postingSignal: string | null, firstSeenAt: string, now: number): boolean {
  const ref = postingSignal ? parseInstant(postingSignal) : parseInstant(firstSeenAt);
  if (ref === null) return true;
  return ref < now - REVIEW_WINDOW_MS;
}

function sanitizeLeadRow(
  rawItem: unknown,
  observedMs: number,
  now: number,
): SourceReviewLead | null {
  if (!rawItem || typeof rawItem !== "object" || Array.isArray(rawItem)) {
    throw new Error("Invalid review lead row.");
  }
  const row = rawItem as Record<string, unknown>;
  if (
    row.delivery_eligible !== false ||
    row.first_publication_verified !== false ||
    row.status !== "needs_review" ||
    row.delivery_disposition !== "unverified_review_only"
  ) {
    throw new Error("Review lead must remain non-deliverable.");
  }
  if (typeof row.provider !== "string" || !PROVIDER_SET.has(row.provider)) {
    return null;
  }
  const provider = row.provider as AgreedProvider;
  const url = cleanUrl(row.url);
  const title = cleanText(row.title, 300);
  if (!url || !title) throw new Error("Invalid review lead link or title.");

  let postingSignal: string | null = null;
  if (row.posting_signal !== null && row.posting_signal !== undefined) {
    const signalMs = parseInstant(row.posting_signal);
    if (signalMs === null || signalMs > now) return null;
    postingSignal = new Date(signalMs).toISOString();
  }
  const firstSeenMs = parseInstant(row.first_seen_at) ?? observedMs;
  if (firstSeenMs > now + 60_000) return null;
  const firstSeenAt = new Date(Math.min(firstSeenMs, now)).toISOString();
  const lastSeenMs = Math.min(parseInstant(row.last_seen_at) ?? observedMs, now);
  const seenCount =
    typeof row.seen_count === "number" &&
    Number.isSafeInteger(row.seen_count) &&
    row.seen_count >= 1
      ? row.seen_count
      : undefined;

  return {
    id: canonicalLeadKey(provider, url),
    provider,
    board: cleanText(row.board, 250),
    title,
    url,
    posting_signal: postingSignal,
    first_seen_at: firstSeenAt,
    last_seen_at: new Date(lastSeenMs).toISOString(),
    review_reason: cleanText(row.review_reason, 120) ?? "needs_review",
    ...(seenCount !== undefined ? { seen_count: seenCount } : {}),
    expired: isLeadExpired(postingSignal, firstSeenAt, now),
    delivery_disposition: "unverified_review_only",
    delivery_eligible: false,
    first_publication_verified: false,
    status: "needs_review",
  };
}

function sanitizeStatuses(raw: unknown): Record<string, string> {
  const statuses: Record<string, string> = {};
  if (raw && typeof raw === "object" && !Array.isArray(raw)) {
    for (const [k, v] of Object.entries(raw as Record<string, unknown>)) {
      const key = cleanText(k, 160);
      const val = cleanText(v, 80);
      if (key && val) statuses[key] = val;
    }
  }
  return statuses;
}

export function sanitizeSourceReviewSnapshot(raw: unknown, now: number): SourceReviewSnapshot {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) {
    throw new Error("Invalid review snapshot.");
  }
  const value = raw as Record<string, unknown>;
  if (
    value.version !== 1 ||
    value.review_only !== true ||
    value.links_published !== 0 ||
    !Array.isArray(value.items) ||
    value.items.length > MAX_SNAPSHOT_ITEMS
  ) {
    throw new Error("Invalid review snapshot envelope.");
  }
  const observedMs = parseInstant(value.observed_at);
  if (observedMs === null || observedMs > now + 60_000) {
    throw new Error("Invalid review snapshot timestamp.");
  }
  const items: SourceReviewLead[] = [];
  for (const rawItem of value.items) {
    const cleaned = sanitizeLeadRow(rawItem, observedMs, now);
    if (cleaned) items.push(cleaned);
  }
  return {
    version: 1,
    mode: cleanText(value.mode, 80) ?? "no_neon_review",
    observed_at: new Date(Math.min(observedMs, now)).toISOString(),
    review_only: true,
    links_published: 0,
    provider_statuses: sanitizeStatuses(value.provider_statuses),
    items: dedupeSourceReviewLeads(items, now),
  };
}

export function sanitizeDurableNeedsReviewResponse(
  raw: unknown,
  now: number,
): SourceReviewPayload {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) {
    throw new Error("Invalid saved review history.");
  }
  const value = raw as Record<string, unknown>;
  if (
    value.storage_mode !== "durable_private_store" ||
    value.delivery_eligible !== false ||
    !Array.isArray(value.items) ||
    value.items.length > MAX_SNAPSHOT_ITEMS
  ) {
    throw new Error("Invalid saved review history envelope.");
  }
  const observedMs =
    value.observed_at === null || value.observed_at === undefined
      ? null
      : parseInstant(value.observed_at);
  if (value.observed_at !== null && value.observed_at !== undefined) {
    if (observedMs === null || observedMs > now + 60_000) {
      throw new Error("Invalid saved review history timestamp.");
    }
  }
  const fallbackMs = observedMs ?? now;
  const rawItems: SourceReviewLead[] = [];
  for (const rawItem of value.items) {
    const cleaned = sanitizeLeadRow(rawItem, fallbackMs, now);
    if (cleaned) rawItems.push(cleaned);
  }
  const items = dedupeSourceReviewLeads(rawItems, now);
  const runsRecorded =
    typeof value.runs_recorded === "number" &&
    Number.isSafeInteger(value.runs_recorded) &&
    value.runs_recorded >= 0
      ? value.runs_recorded
      : 0;
  const activeCount = items.filter((item) => !item.expired).length;
  const expiredCount = items.length - activeCount;
  const reportedTotal =
    typeof value.total === "number" &&
    Number.isSafeInteger(value.total) &&
    value.total >= items.length
      ? value.total
      : items.length;
  const reportedActive =
    typeof value.active_count === "number" &&
    Number.isSafeInteger(value.active_count) &&
    value.active_count >= 0
      ? value.active_count
      : activeCount;
  const reportedExpired =
    typeof value.expired_count === "number" &&
    Number.isSafeInteger(value.expired_count) &&
    value.expired_count >= 0
      ? value.expired_count
      : expiredCount;

  return {
    storage_mode: "durable_private_store",
    history_complete: value.history_complete === true,
    observed_at: observedMs !== null ? new Date(Math.min(observedMs, now)).toISOString() : null,
    runs_recorded: runsRecorded,
    total: reportedTotal,
    active_count: reportedTotal > items.length ? reportedActive : activeCount,
    expired_count: reportedTotal > items.length ? reportedExpired : expiredCount,
    provider_statuses: sanitizeStatuses(value.provider_statuses),
    items,
    delivery_eligible: false,
  };
}

export function dedupeSourceReviewLeads(
  leads: SourceReviewLead[],
  now: number,
): SourceReviewLead[] {
  const byKey = new Map<string, SourceReviewLead>();
  for (const lead of leads) {
    if (!PROVIDER_SET.has(lead.provider)) continue;
    const url = cleanUrl(lead.url);
    if (!url) continue;
    const signalMs = lead.posting_signal ? parseInstant(lead.posting_signal) : null;
    if (signalMs !== null && signalMs > now) continue;
    const firstSeenMs = parseInstant(lead.first_seen_at);
    if (firstSeenMs === null || firstSeenMs > now + 60_000) continue;
    const key = canonicalLeadKey(lead.provider, url);
    const prior = byKey.get(key);
    if (!prior) {
      const normalizedFirst = new Date(Math.min(firstSeenMs, now)).toISOString();
      byKey.set(key, {
        ...lead,
        id: key,
        url,
        first_seen_at: normalizedFirst,
        expired: isLeadExpired(lead.posting_signal, normalizedFirst, now),
        delivery_eligible: false,
        first_publication_verified: false,
        status: "needs_review",
      });
      continue;
    }
    const priorFirst = parseInstant(prior.first_seen_at) ?? firstSeenMs;
    const priorSignal = prior.posting_signal ? parseInstant(prior.posting_signal) : null;
    const priorLast = parseInstant(prior.last_seen_at) ?? 0;
    const curLast = parseInstant(lead.last_seen_at) ?? 0;
    const chosen = curLast >= priorLast ? lead : prior;
    const keptSignal =
      priorSignal !== null && (signalMs === null || priorSignal < signalMs)
        ? prior.posting_signal
        : lead.posting_signal ?? prior.posting_signal;
    const keptFirst = new Date(Math.min(priorFirst, firstSeenMs, now)).toISOString();
    byKey.set(key, {
      ...chosen,
      id: key,
      url: curLast >= priorLast ? url : prior.url,
      first_seen_at: keptFirst,
      last_seen_at: new Date(Math.max(priorLast, curLast)).toISOString(),
      posting_signal: keptSignal,
      expired: isLeadExpired(keptSignal, keptFirst, now),
      delivery_eligible: false,
      first_publication_verified: false,
      status: "needs_review",
    });
  }
  return [...byKey.values()]
    .sort((a, b) => {
      if (a.expired !== b.expired) return a.expired ? 1 : -1;
      const aTime = a.posting_signal ? parseInstant(a.posting_signal) : null;
      const bTime = b.posting_signal ? parseInstant(b.posting_signal) : null;
      if (aTime !== null && bTime === null) return -1;
      if (aTime === null && bTime !== null) return 1;
      if (aTime !== null && bTime !== null && aTime !== bTime) return bTime - aTime;
      return a.url.localeCompare(b.url);
    })
    .slice(0, MAX_SNAPSHOT_ITEMS);
}

export function extractSealedEnvelope(log: string): string | null {
  const matches = log
    .split("\n")
    .filter((line) => /^(?:\S+ )?JOBSIFT_SOURCE_REVIEW_SEALED=/.test(line.trim()));
  if (matches.length === 0) return null;
  if (matches.length > 1) throw new Error("Ambiguous sealed review output.");
  const line = matches[0].trim();
  return line.slice(line.indexOf(SEALED_REVIEW_MARKER) + SEALED_REVIEW_MARKER.length).trim();
}

export function readSealedSourceReview(
  log: string,
  provisioningKey: string,
  now: number,
): SourceReviewSnapshot | null {
  const envelope = extractSealedEnvelope(log);
  if (!envelope) return null;
  const plaintext = decryptProvisioningPayload(provisioningKey, envelope);
  if (!plaintext) throw new Error("Could not decrypt review snapshot.");
  const parsed: unknown = JSON.parse(plaintext);
  return sanitizeSourceReviewSnapshot(parsed, now);
}

export function mergeSourceReviewSnapshots(
  snapshots: SourceReviewSnapshot[],
  now: number,
): SourceReviewPayload {
  if (snapshots.length === 0) {
    return {
      storage_mode: "transient_sealed_logs",
      history_complete: false,
      observed_at: null,
      runs_recorded: 0,
      total: 0,
      active_count: 0,
      expired_count: 0,
      provider_statuses: {},
      items: [],
      delivery_eligible: false,
    };
  }
  const ordered = [...snapshots].sort(
    (a, b) => (parseInstant(a.observed_at) ?? 0) - (parseInstant(b.observed_at) ?? 0),
  );
  const statuses: Record<string, string> = {};
  const allLeads: SourceReviewLead[] = [];
  for (const snapshot of ordered) {
    Object.assign(statuses, snapshot.provider_statuses);
    allLeads.push(...snapshot.items);
  }
  const items = dedupeSourceReviewLeads(allLeads, now);
  const activeCount = items.filter((item) => !item.expired).length;
  return {
    storage_mode: "transient_sealed_logs",
    history_complete: false,
    observed_at: ordered[ordered.length - 1].observed_at,
    runs_recorded: snapshots.length,
    total: items.length,
    active_count: activeCount,
    expired_count: items.length - activeCount,
    provider_statuses: statuses,
    items,
    delivery_eligible: false,
  };
}
