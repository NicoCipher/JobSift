export type ReceiptReport = {
  confirmedLinks: number;
  complete: boolean;
  windowStart: string;
  windowEnd: string;
};

function validCount(value: unknown): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 0;
}

// New optional evidence is not a premise for command readiness. Old and
// malformed reports remain unknown without invalidating existing controls.
export function projectReceiptReport(source: Record<string, unknown>): ReceiptReport | null {
  const { receipt_confirmed_links: count, receipt_report_complete: complete,
    delivery_report_window_start: start, delivery_report_window_end: end, delivered_today: cap } = source;
  if (!validCount(count) || !validCount(cap) || count > cap || typeof complete !== "boolean" ||
      typeof start !== "string" || typeof end !== "string") return null;
  const from = Date.parse(start), to = Date.parse(end);
  // Includes DST transitions without interpreting a date in the browser zone.
  if (!Number.isFinite(from) || !Number.isFinite(to) || to - from < 22 * 3_600_000 || to - from > 26 * 3_600_000) return null;
  return { confirmedLinks: count, complete, windowStart: new Date(from).toISOString(), windowEnd: new Date(to).toISOString() };
}

export type ReceiptSummary = { value: string; title: string; detail: string };

export function summarizeReceiptReports(reports: (ReceiptReport | null | undefined)[], observedAt: string | null, now = Date.now()): ReceiptSummary {
  const unknown = { value: "—", title: "Links confirmed by JobSift", detail: "No confirmed receipt count in the latest report." };
  if (!reports.length || !observedAt) return unknown;
  const observed = Date.parse(observedAt);
  if (!Number.isFinite(observed) || observed > now) return unknown;
  let total = 0, partial = false, stale = false;
  for (const report of reports) {
    if (!report || !validCount(report.confirmedLinks) || typeof report.complete !== "boolean") return unknown;
    const from = Date.parse(report.windowStart), to = Date.parse(report.windowEnd);
    if (!Number.isFinite(from) || !Number.isFinite(to) || observed < from || observed >= to) return unknown;
    total += report.confirmedLinks;
    if (!Number.isSafeInteger(total)) return unknown;
    partial ||= !report.complete;
    stale ||= now >= to;
  }
  return {
    value: partial ? (total ? `${total.toLocaleString()}+` : "—") : total.toLocaleString(),
    title: stale ? "Last reported confirmations" : "Links confirmed by JobSift",
    detail: stale ? "A Sheet’s day has changed since this report. Check status for current counts." : partial
      ? "Some delivered batches lack matching receipts. Only verified confirmations are counted."
      : "Receipts for each Sheet’s current day. Cap counts also include observed rows.",
  };
}
