export const REVIEW_MARKER = "JOBSIFT_TEAMTAILOR_REVIEW=";
export const REVIEW_WINDOW_MS = 72 * 60 * 60 * 1000;

export type TeamtailorLead = {
  listing_url: string;
  title: string;
  advertised_at: string;
  regions: string[];
};

const DIRECT_LINK = /^https:\/\/[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.teamtailor\.com\/jobs\/[1-9][0-9]{0,19}-[a-z0-9][a-z0-9-]{0,220}$/;
const INSTANT = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})$/;

export function readTeamtailorReview(log: string, now: number): TeamtailorLead[] {
  const reports = log.split("\n").filter((line) => /^(?:\S+ )?JOBSIFT_TEAMTAILOR_REVIEW=/.test(line));
  if (reports.length !== 1) throw new Error("Expected one Teamtailor snapshot");
  const envelope = JSON.parse(reports[0].slice(reports[0].indexOf(REVIEW_MARKER) + REVIEW_MARKER.length));
  if (envelope?.version !== 1 || envelope?.review_only !== true ||
      !Array.isArray(envelope.items) || envelope.items.length > 25) throw new Error("Invalid Teamtailor snapshot");
  const leads = new Map<string, TeamtailorLead>();
  for (const row of envelope.items) {
    if (row?.first_publication_verified !== false ||
        typeof row.listing_url !== "string" || !DIRECT_LINK.test(row.listing_url) ||
        typeof row.title !== "string" || row.title.length > 180 || !row.title.trim() ||
        typeof row.advertised_at !== "string" || !INSTANT.test(row.advertised_at) ||
        !Array.isArray(row.regions) || !row.regions.length || row.regions.length > 40 ||
        !row.regions.every((region: unknown) => typeof region === "string" && /^[-a-z ]{2,40}$/.test(region))) {
      throw new Error("Invalid Teamtailor lead");
    }
    const advertised = Date.parse(row.advertised_at);
    if (!Number.isFinite(advertised) || advertised > now) throw new Error("Invalid advertised date");
    if (advertised < now - REVIEW_WINDOW_MS) continue;
    const id = row.listing_url.slice(0, row.listing_url.indexOf("-", row.listing_url.indexOf("/jobs/")));
    leads.set(id, {
      listing_url: row.listing_url,
      title: row.title,
      advertised_at: row.advertised_at,
      regions: row.regions,
    });
  }
  return [...leads.values()].sort((a, b) => Date.parse(b.advertised_at) - Date.parse(a.advertised_at));
}
