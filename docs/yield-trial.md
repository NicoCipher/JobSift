# Measure one client day

Approval required. Refresh Live Job Inventory is live and may publish to every
active profile. Before dispatch, verify the approved revision, Cypher destination,
timezone, quota, review state, other active destinations and remaining free
transfer allowance. Stop if other destinations could receive unapproved writes.
Keep history, journal, filters, concurrency and the check budget intact.

1. Freeze the same board responses, clock, SearchBrief, prior history and inventory
   for offline comparison on both commits. Record added and lost identities at
   each gate. Replay output is never a Sheet addition.
2. For the approved local midnight-to-midnight window, snapshot Sheet links,
   earlier history and the database transfer counter. Use the existing manual
   workflow only for approved uncovered slots, never alongside a running refresh.
   For parity with the scheduled path use Workday 25 (manual defaults to 1),
   detail concurrency 4, fast cohorts 6, extra budget 100, backup timer false.
   Include all existing background runs in the window. Record commit, run IDs,
   workflow durations, board failures, throttling and remaining free allowance
   after each run. Stop manual checks on incomplete fan-in, journal discrepancies,
   rising throttling or projected budget breach. Do not retry uncertain writes.
3. Reconcile the closing Sheet against the journal and snapshots. Keep private
   files outside Git. Supply delta.json containing new_links, a list of canonical
   URLs confirmed by exact delivered batches and newly present in Cypher, absent
   from opening links and history. Supply regions.json mapping only independently
   verified canonical URLs to US, Europe or both. Require open official apply,
   first posted within 72 hours at delivery, application development, eligible
   fully remote geography and no mandatory recurring attendance. Omit unknowns.
   Supply measured database transfer in bytes only if attributable to this
   window. Record shared traffic separately.

    python -m job_scout.yield_trial runs/*/report.json --delta delta.json --regions regions.json --db-bytes 123

Replace 123 with the measured delta or omit the flag. The offline summarizer
trusts reconciled inputs. It cannot validate their provenance or window. Both
regions share a separate bucket counted once. The denominator includes failed
and partial checks. Collection seconds sum intervals, excluding queue, fan-in
and delivery. Report Actions runtime separately. Missing receipts or uncounted
failed checks invalidate the daily rate. Carry-in inventory can contribute to
delivery. Compare matched days across at least a week before assessing 500/day.

## Historical smoke check

Refresh runs 48969056549, 49017675652, 49115637251 and 49213726439 span
Dec 12–14, 2026. Their original reports total 1525 checks (1235 successes,
17 partial, 273 failed), 108204 raw posts, 20807 trustworthy timestamps,
1743 observations at most 24 hours old and 955.248 collection seconds.
These are repeated observations. The reports alone establish neither new links
nor transfer. Missing evidence produces nulls.

## Matched component replays against 75b7e639

Separate candidate branches, synthetic inputs. On two Workable rows with a
502 then two successful detail responses available, dated records rose from
1/2 to 2/2 at a cost of 2 to 3 detail requests within the existing eight.
On six attendance descriptions, detection of mandatory recurring visits rose
from 1/4 to 4/4. Neither control was rejected in either version. These measure
different gates and cannot be added or extrapolated to production. The six
real Greenhouse witnesses in validation/verified_greenhouse_intake_v1 were
already older than 72 hours on Dec 16. None can substantiate incremental yield.

## Check budget opportunity

The same 62 Ashby, Lever or Greenhouse targets returned invalid_target in
all four observed runs. Collection starts were about 8, 18 and 15 hours apart.
Without intervening evidence, earlier receipts lie outside the six-hour
fairness hint. Replay a longer deferral against complete history before any
change. Up to 62 of 388 checks in the fourth run could be examined for
reallocation after three prior failures. The sample cannot establish that all
would qualify or that replacement boards would produce any verified links.
Keep periodic rechecks and measure recovered boards as well as lost coverage.

## Six-request substitution, December 16

See PR #223 for the independent historical selection test. Six of 62 repeat failures (9.7%) were eligible for temporary deferral in the model and returned zero jobs in the held-out run. The other 382 planned checks remain intact. No live checks were rescheduled.

Separately, inspect four public Greenhouse board listings and two employer pages. Each listing or job page uses one logical request slot. The trial models 4 + 2 against six failed listing calls. Browser network traffic, redirects, research lookups and retries are not a wire-level cost measurement. This was a manual evidence review, not a live collector run. Only use this allocation with a hard six-call cap and all transport attempts charged in any future trial.

The following roots came from the company backlog and were absent from the #181 parent registry. Use first_published and a fixed 72-hour window ending Dec 16 at 05:30 UTC. Title screening is only for triage.

| Official listing | Listed | Fresh | Fresh engineer or developer titles |
| --- | ---: | ---: | ---: |
| [Coinbase](https://boards-api.greenhouse.io/v1/boards/coinbase/jobs) | 225 | 5 | 2 |
| [Airbnb](https://boards-api.greenhouse.io/v1/boards/airbnb/jobs) | 172 | 11 | 0 |
| [Elastic](https://boards-api.greenhouse.io/v1/boards/elastic/jobs) | 302 | 6 | 1 |
| [Okta](https://boards-api.greenhouse.io/v1/boards/okta/jobs) | 341 | 19 | 9 |

- [Coinbase 8401028](https://www.coinbase.com/careers/positions/8401028?gh_jid=8401028) was posted Dec 16 at 01:00:40 UTC. US remote backend work with an application button, but quarterly in-person sessions are expected. Exclude. The other engineering role was in Singapore.
- [Elastic 8487295](https://jobs.elastic.co/jobs?gh_jid=8487295) was posted Dec 15 at 13:49:06 UTC. The page offered applications for core search infrastructure across ten European countries. Distributed team language and flexible locations for some roles do not confirm this position is fully remote. Hold for review.
- Okta's engineering titles offered no explicit fully remote US or European placement in their location fields. Do not infer eligibility from a city or country. Airbnb had no qualifying engineering title in this window.

**Zero additional verified jobs** in the inspected sample. No Sheet additions or incremental daily rate inferred. These are separate observations at different dates, not a matched historical replacement feed. Original provider responses can change. Recheck the official pages before relying on any role.

## Repeat-employer test on December 16

At 05:40 UTC, screen four public boards (Affirm, Doximity, Grafana Labs and Twilio) and inspect one application within the six-slot model. These are logical pages, not measured HTTP traffic. The independent history-based ranking in #223 also picked Affirm as its one returning board. The existing #181 parent listed it as active. It was absent from the attempted lists for #176–179 and #181. None of these runs postdates this job.

[Affirm, Staff Software Engineer, Backend (AI Enablement)](https://job-boards.greenhouse.io/affirm/jobs/8223487003), JR104725. [Board](https://boards-api.greenhouse.io/v1/boards/affirm/jobs) first publication was Dec 15 at 23:08:38 UTC. The application form was open. The job is Remote US and builds internal software for code review and coding agents. The general policy mentions occasional office requirements for some positions and an onboarding invitation. No recurring attendance requirement appeared for this role. The strict US matcher returned strong_match on the board fields and relevant job text excerpts. The 72-hour check passed. Neither the posting ID nor the title at this employer appeared in the 112-row US snapshot.

One additional verified sourcing candidate versus zero in the previous screen. Zero Sheet writes. No journal or full historical suppression check, no measured delivery gain and no evidence this would have been available during the historical run. The current screen and retrospective allocation are distinct. Revalidate before any later use.
