/** Shape the country input without guessing a country from a region or a truncated string. */
export function onboardingCountryCodes(value: unknown): string[] | null {
  if (!Array.isArray(value) || value.length < 1 || value.length > 64) return null;
  const codes: string[] = [];
  for (const raw of value) {
    if (typeof raw !== "string" || !/^[A-Za-z]{2}$/.test(raw.trim())) return null;
    codes.push(raw.trim().toUpperCase());
  }
  // The backend validates actual ISO membership before provisioning.
  return [...new Set(codes)];
}
