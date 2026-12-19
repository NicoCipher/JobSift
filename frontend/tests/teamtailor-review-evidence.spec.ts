import { expect, test } from "@playwright/test";
import { readTeamtailorReview } from "../lib/teamtailor-review";

const now = Date.parse("2026-12-19T12:00:00Z");
const base = {
  listing_url: "https://employer.teamtailor.com/jobs/42-test",
  title: "Engineer",
  regions: ["united kingdom"],
  advertised_at: "2026-12-18T10:00:00+00:00",
  first_publication_verified: false,
};
const wrap = (items: unknown[]) =>
  "2026-12-19T12:00:00.000Z JOBSIFT_TEAMTAILOR_REVIEW=" + JSON.stringify({ version: 1, review_only: true, items });

test("extracts all qualifying leads and expires stale rows", () => {
  const result = readTeamtailorReview(wrap([
    base,
    { ...base, listing_url: base.listing_url.replace("42-test", "42-renamed") },
    { ...base, listing_url: base.listing_url.replace("42-test", "43-old"), advertised_at: "2026-12-16T11:59:59Z" },
    { ...base, listing_url: base.listing_url.replace("42-test", "44-now") },
  ]), now);
  expect(result.map((row) => row.listing_url)).toEqual([
    base.listing_url.replace("42-test", "42-renamed"),
    base.listing_url.replace("42-test", "44-now"),
  ]);
});

test("rejects external links, delivery claims, and ambiguous evidence", () => {
  expect(() => readTeamtailorReview(wrap([{ ...base, listing_url: "https://employer.teamtailor.com.evil.invalid/jobs/42-test" }]), now)).toThrow();
  expect(() => readTeamtailorReview(wrap([{ ...base, first_publication_verified: true }]), now)).toThrow();
  expect(() => readTeamtailorReview(wrap([base]) + "\n" + wrap([base]), now)).toThrow();
});
