# No-Neon company and job search

Run from the repository root:

```sh
python -m validation.no_neon_discovery.search
```

The manual Review source search workflow invokes this entry point; it does not
change either production workflow, a schedule, or delivery. It does not load
Neon or Sheets credentials. The GitHub run publishes counts only, not raw rows
or descriptions.

Company search reuses the local discovery wrapper with at most three health
checks. This is not a hard cap for the separate Common Crawl index discovery
requests. The discovery result is not admitted to the live registry. Company
search failure does not stop the job collector pass.

Job search uses one rotating board per supported provider from the pinned
registry, plus one board from the existing native Workable allowlist. If the
pinned registry has no SmartRecruiters board, use its documented ServiceNow
public control only for this run, never for admission. Core board collection uses at most 12
HTTP attempts; no redirects or automatic
transport retries, and only Workday's public read-only job-search POST is
allowed. Explicit `--skip-discovery` skips Common Crawl entry discovery.

Every resulting job is review-only, not a first-publication claim, deduped
delivery result or Sheets candidate. The three optional public controls allow at most four requests per board.
Personio, Teamtailor, and Recruitee use one-request XML review controls.
Recruitee uses Tellent’s own public jobs feed and its observed offers schema.
Total job-side attempts are capped at 27, separate from the existing Common Crawl flow. Rippling and BambooHR are outside this work.
