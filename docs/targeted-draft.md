# Targeted JobSift draft

This is a rehearsal against #228. Keep the ordinary inventory and scheduled workflows unchanged. Production delivery is disabled. Keep all private inputs and results outside Git and GitHub Actions.

## Search

Run `python -m job_scout.targeted --queries` to generate public searches. Use the resulting queries in a search service, log each attempt including failures and retries, and save the query strings and direct links as the lists `queries` and `urls` in public-leads.json. Include a maximum of twenty attempts. Optional `recent` contains the last two public evidence summaries for ranking. No private data belongs here. The draft supports direct Greenhouse leads only. It rechecks the six named postings separately from discovery. Never count their reappearance as new supply.

## Verify

In a clean public workspace run `python -m job_scout.targeted` once. The existing trial ledger charges search, listings and details and applies the original caps. The narrower shortlist permits up to 60 employers and 120 postings including the six. No redirects or automatic retries. Missing timestamps and conflicting identities fail verification. The brief and attendance rules see the full employer text in memory. Only short excerpts, a content fingerprint, match decision and identity evidence leave the process. Check the run ID, pinned commit and printed SHA-256 privately before review. Review all regional restrictions, application duties and remote policy. Do not count automation alone as final approval.

## Deliver

Private rehearsals use `targeted_delivery.rehearse` with an initialized disposable SQLite test copy, a memory gateway, the destination registration and a reviewed allowlist. Provide an allowance callback returning the free allowance, usage and a conservative upper bound for all remaining operations in bytes. Local fixtures simulate these values. Bind approvals to the exact digest. Pin both tabs. Require the active automatic US profile and enforce its remaining quota and the existing brief's one-job-per-employer rule. The six candidates are one scope. Do not send an extra batch for the second Reddit role. Retry by reconciling the exact batch only. Confirm the journal and read back its batch markers before counting. Never report test rows as live deliveries.

Before live integration, require the existing shared delivery lock around the entire private phase, a verified private tab pin, and a bounded production registration and recovery path. Keep at least 1 GB unused after all active transfers, connections and recovery. The arithmetic helper is no substitute for an enforceable forecast. Do not substitute a local journal or a separate Sheets writer.

Use `targeted_day.report` privately with a complete run ledger, baseline identities and regional roles, and only journal and sheet confirmed receipts. Include failed requests. A run with no reviewed outcomes still contributes to cost. Close only after Lagos midnight and ledger reconciliation. Count first postings that day separately from unseen older jobs within 72 hours. Delivery dates come from receipts. A snapshot cannot observe vacancies that closed between checks. The first milestone is 250 new verified links across both regions per complete Lagos day.
