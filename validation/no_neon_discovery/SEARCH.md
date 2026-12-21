# No-Neon company and job search

Run from the repository root:

```sh
python -m validation.no_neon_discovery.search
```

The manual Review source search workflow invokes this entry point; it does not
change either production workflow, a schedule, or delivery. It does not load
Neon or Sheets credentials. The GitHub step summary publishes counts only, not
raw rows or descriptions; when `JOBSIFT_PROVISIONING_KEY` is configured, a
separate sealing step encrypts review-only links (`v1` AES-256-GCM) for the
private owner-authenticated Review page so plaintext links never enter public
logs or artifacts.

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
