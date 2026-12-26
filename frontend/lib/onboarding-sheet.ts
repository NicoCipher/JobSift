export const sheetMappingFields = [
  { key: "Job Title", label: "Job title", required: true },
  { key: "Company Name", label: "Company", required: true },
  { key: "Job Link", label: "Application link", required: true },
  { key: "Job Platform", label: "Source", required: false },
  { key: "Job Description", label: "Description", required: false },
] as const;

const sheetIdPattern = /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/;

export type SheetTarget = { url: string; tab: string };
export type SheetInspection = {
  target: SheetTarget;
  tabs: string[];
  selected_tab: string;
  headers: string[];
  proposed_mapping: Record<string, string>;
  missing_required_fields: string[];
};

export function validSheetLink(value: string): boolean {
  try {
    const url = new URL(value.trim());
    if (url.protocol !== "https:" || url.username || url.password || url.port) return false;
    if (!["docs.google.com", "drive.google.com"].includes(url.hostname)) return false;
    const parts = url.pathname.split("/").filter(Boolean);
    const index = parts.indexOf("d");
    if (url.hostname === "docs.google.com" && parts[0] !== "spreadsheets") return false;
    const id = index >= 0 ? parts[index + 1] : url.hostname === "drive.google.com" ? url.searchParams.get("id") : null;
    return typeof id === "string" && sheetIdPattern.test(id);
  } catch {
    return false;
  }
}

export function currentSheetInspection(
  inspection: SheetInspection | null,
  target: SheetTarget,
): SheetInspection | null {
  return inspection && inspection.target.url === target.url.trim() &&
    inspection.target.tab === target.tab.trim() ? inspection : null;
}

export function uniqueSheetHeaders(headers: string[]): string[] {
  return headers.filter((header) => Boolean(header.trim()) && headers.indexOf(header) === headers.lastIndexOf(header));
}

export function readSheetInspection(value: unknown, target: SheetTarget): SheetInspection | null {
  if (!value || typeof value !== "object" || Array.isArray(value) || !validSheetLink(target.url)) return null;
  const data = value as Record<string, unknown>;
  const strings = (value: unknown): value is string[] =>
    Array.isArray(value) && value.every((item) => typeof item === "string");
  if (!strings(data.tabs) || !strings(data.headers) || !strings(data.missing_required_fields) ||
      data.selected_tab !== target.tab || data.tabs.filter((tab) => tab === target.tab).length !== 1 ||
      !data.proposed_mapping || typeof data.proposed_mapping !== "object" || Array.isArray(data.proposed_mapping)) return null;
  const candidates = data.proposed_mapping as Record<string, unknown>;
  const headers = uniqueSheetHeaders(data.headers);
  const proposed: Record<string, string> = {};
  for (const field of sheetMappingFields) {
    const header = candidates[field.key];
    if (typeof header === "string" && headers.includes(header)) proposed[field.key] = header;
  }
  return {
    target: { ...target },
    tabs: data.tabs,
    selected_tab: target.tab,
    headers: data.headers,
    proposed_mapping: proposed,
    missing_required_fields: data.missing_required_fields,
  };
}

export function sheetMappingReady(
  inspection: SheetInspection | null,
  mapping: Record<string, string>,
): boolean {
  if (!inspection) return false;
  const headers = uniqueSheetHeaders(inspection.headers);
  const fields = new Set<string>(sheetMappingFields.map((field) => field.key));
  const entries = Object.entries(mapping);
  return sheetMappingFields.filter((field) => field.required).every((field) => Boolean(mapping[field.key])) &&
    entries.every(([field, header]) => fields.has(field) && headers.includes(header)) &&
    new Set(entries.map((entry) => entry[1])).size === entries.length;
}


export function matchesOnboardingReceipt(
  receipt: { operation?: unknown; request_id?: unknown; control_request_id?: unknown } | undefined,
  operation: string,
  requestId: string,
  controlRequestId: string,
): boolean {
  return receipt?.operation === operation && receipt.request_id === requestId &&
    receipt.control_request_id === controlRequestId;
}
