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
registry, plus one board from the existing native Workable allowlist. The pinned
registry may not have a SmartRecruiters board; in that case it reports
`no_approved_board` instead of a false zero. Job collection uses at most 12
HTTP attempts across the supported job providers; no redirects or automatic
transport retries, and only Workday's public read-only job-search POST is
allowed. Explicit `--skip-discovery` skips Common Crawl entry discovery.

Every resulting job is review-only, not a first-publication claim, deduped
delivery result or Sheets candidate. The remaining six adapters are reported as
`not_wired_in_this_lane` until their exact approved boards and review contracts
are connected. Rippling and BambooHR are outside this work.
