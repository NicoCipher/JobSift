# Recover posting-only indexed vacancies without changing verification

Headcount Labs' documented `has_application_url=true` filter includes
only jobs with a posting whose application URL is known to the index.
The separate `posting_url` is the source's listing page; a source may
omit its application URL. The provider's own guide permits either URL.
JobSift already extracts precise posting URLs and verifies the actual
employer details. Requiring an index application URL was therefore an
unnecessary discovery gate, not a client eligibility rule. Omit only
that filter from the new normal automatic Headcount search; keep country,
remote, role, currentness, stale and posted-since constraints, exact ATS
coordinates, verification, 72-hour freshness, duplicate protection,
delivery rules, and request/record ceilings unchanged. URL-less records
may now consume an index record but are rejected locally before employer
requests. No measured actual yield or real cost claim.

A query cursor is bound to filters, limit, projection and snapshot.
For a compatible unfinished legacy scope, retain the exact old
`has_application_url=true` query and existing projection/page hash/cursor
until its terminal completion. New searches have explicit
`url_filter=exact_url_local_v1` in the persisted query **scope**, not as a
provider query parameter. A completed legacy scope starts one already
bounded recent 84h search without inheriting the old incomplete coverage
watermark. The existing capped page/region scheduling then persists the
new scope and its regular watermark, so subsequent completed new-scope
searches use normal updated-since overlap; no repeated migration reset.
Malformed/expired legacy states do not enable a changed filter on an
old continuation; existing validation/reseed remains under the old
query for that invocation. No second cursor/storage, parallel lane,
quota increase, or unbounded full inventory refresh. A pending page
without its authorized verification handler continues to hold.

Synthetic normal entrypoint proof using a fake SmartRecruiters board:
old scope 0 records/0 employer GETs/0 persisted; new scope 3 charged
records (one exact posting-only opening, an alias duplicate and one
URL-less record), 1 employer GET, 1 unique persisted, 1 duplicate and
URL-less rejection before employer GET; third run uses normal watermark,
0 records/0 employer GETs, monthly usage unchanged after +3. A separate synthetic cap fixture has
one remaining monthly record: the overlap requests limit 1, charges exactly
1 and pins the continuation; at exhaustion the next run sends zero
requests and leaves the pinned cursor intact. Existing
strict official detail and separate disposable application-form test
select one unique fresh 8h US remote software opening with visible native
application controls. No actual employer or index call, real client
data, Neon, Sheets, delivery, or scheduler activity.

The separately pinned manual `run_live_job_level_check` diagnostic is
**unchanged** and retains its previously approved application-URL query
contract. It is not a measure of the newly broadened normal query's
yield until separately reviewed. Any real before/after measurement
requires separately authorized bounded production-independent test.

Primary provider references:
- [OpenAPI reference](https://headcountlabs.com/docs/openapi-reference/)
  (distinct application and posting URL filters/field-state semantics)
- [Backfill guide](https://headcountlabs.com/resources/backfill-a-job-board/)
  (either original URL can lead to employer; count before fetching)
