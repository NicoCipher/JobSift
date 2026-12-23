# No-Neon company and job search

Run from the repository root:

```sh
python -m validation.no_neon_discovery.search
```

The manual Review source search workflow invokes this entry point; it does not
change either production workflow, a schedule, or delivery. It does not load
Neon or Sheets credentials. The GitHub run publishes counts only, not raw rows
or descriptions.

Company search rotates one Common Crawl query, with no index retries,
five-second index request timeouts, a 45-second subprocess deadline, and at
most three board health checks. A timed-out child reports unknown completion. The discovery result is not admitted to the live registry. Company
search failure does not stop the job collector pass.

Job search uses one rotating board per supported provider from the pinned
registry, plus one board from the existing native Workable allowlist. If the
pinned registry has no SmartRecruiters board, use its documented ServiceNow
public control only for this run, never for admission. Core board collection uses at most 10
HTTP attempts; no redirects or automatic
transport retries, and only Workday's public read-only job-search POST is
allowed. Explicit `--skip-discovery` skips Common Crawl entry discovery.

Every resulting job is review-only, not a first-publication claim, deduped
delivery result or Sheets candidate. The three optional public controls allow at most four requests per board.
Personio, Teamtailor, and Recruitee use one-request XML review controls.
Recruitee uses Tellent’s own public jobs feed and its observed offers schema.
Total job-side attempts are capped at 25, separate from the existing Common Crawl flow. Rippling and BambooHR are outside this work.

Workday makes one first-page search POST, never retries a rate limit, and never
treats first-page observations as verified matches. Gem reports counts by
evidence, timeout and detail-budget failure mode instead of just partial.

If the public index is down, supply up to three exact public posting URLs from
a separate public search with repeated `--board-url` (or the manual workflow
input, one per line). JobSift checks previously unseen supported boards with
the real collectors; known boards cost no requests. This is assisted
verification, not automated employer discovery or approval to add a source.

The supplemental review also accepts direct Greenhouse (global), Ashby and
Lever (global/EU) company board URLs. A board and one of its posting URLs
consume at most one board check. This is review evidence, not admission.

### Private local incremental review

A local caller may reuse the same **private, untracked** file between review
commands: `python -m validation.no_neon_discovery.search --skip-discovery
--review-feed-checkpoint /path/to/private-review-feeds.json`. Create the
parent directory first. The bounded 0600 file contains only compact parsed
review rows and response validators, not descriptions or raw feed bodies.
Do not commit or upload it. The default GitHub review does not retain this
state, so its European controls remain cold across runs.

Personio, Teamtailor and Recruitee use the existing scoped XML/RSS endpoints
(one request each). If the publisher provides an ETag, the same endpoint gets
a conditional request for up to 24 hours; an accepted 304 downloads zero
body bytes and re-evaluates the saved review rows at the current time.
Feeds that ignore the condition still get checked normally and report local
new/changed/unchanged counts. Feed omissions never prove job closure, recent
feed dates never prove original posting age, and an invalid/incomplete
response does not replace the last valid local evidence.

Pinpoint, Breezy HR and Gem use their smallest approved public JSON board
indexes and the existing capped exact detail reads. Gem's review control
skips a detail only for a valid employer first-post timestamp strictly
older than 72 hours; the exact list/detail date agreement gate makes such
a listing ineligible regardless of detail. Unknown dates and later
postings still use the existing evidence checks. Their review reports
record actual response body bytes consumed. The list does not prove
that independently fetched detail data is unchanged; without durable
verified detail validators, no warm detail skips are claimed. Neither
route writes to production or publishes links.
