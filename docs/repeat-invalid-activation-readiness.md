# Repeat-invalid planner: activation readiness remains held

The static #154 replay reported three separate archived attempts each for 62
then-approved routes (20 Ashby, 33 Greenhouse, 9 Lever). That did not measure
the live overlay or prove that all 62 routes would otherwise win slots. The
existing PostgreSQL test already covers same-provider displacement, an
unchanged slot count and observations, the then-current six-hour stop, and malformed
start handling. Existing SQLite controls cover newer success, partial and
throttle, and replayed attempts. This evidence does not call the providers.

Three additional disposable PostgreSQL controls test the real planner input:
the exact seven-day start boundary; admission overlay vs a discovered but
unapproved target; and the fail-open readiness gap below.

- At the time of this earlier checkpoint, the CLI transport was `plan --defer-repeated-invalid-targets`. The
  checked-in native refresh workflow does not pass it. The CLI loads target
  selection state **after** constructing the admission overlay. A still
  approved admitted board can therefore receive the hint, while a discovered
  but unapproved board cannot. Do not describe today's scope as static only.
- The earlier query could lose a newer committed receipt because its
  malformed target completion sorted below a textual lower bound. Candidate
  anchoring may now use an indexed loose window, but does not authorize a
  hint; the planner reads and validates exact route evidence first and ranks
  parsed UTC times in Python. A malformed or ambiguous recent receipt keeps
  only its route in ordinary fairness. A valid newer throttle, partial or
  success still ends the hint. A matching time at the fourth/latest-three
  boundary cannot be used as proof of three consecutive attempts.
- The proof reads no more than 256 observations plus one overflow detection
  row per candidate route. PostgreSQL uses batches of indexable exact-route
  probes; SQLite executes the same limited probes locally. A route exceeding
  the budget receives no hint rather than trusting an incomplete history.
  This deliberately sacrifices the optional optimization for long histories;
  the normal fairness path remains available.

No provider, live DB, Sheet or workflow was used. No active flags, slot budgets, routes, jobs, invalidation or cron are changed.
The correction only runs within the existing explicitly opted-in planner hint.

## Before even proposing activation

1. Recheck the bounded reader with representative archived volumes on a
   disposable target before any pilot. PostgreSQL/SQLite regression coverage
   is not a production query-cost measurement.
2. Explicitly choose whether admitted overlay routes are allowed and pin the
   approved exact identities. Do not silently enlarge a static-board trial.
3. On disposable archived inputs only, compare default vs trial for the same
   exact registry/overlay and cohort. Run planning alone, no collection,
   fan-in, provider requests or delivery. Require unchanged per-provider
   slots/fairness floors, no storage/journal/job/invalidation writes, bounded
   query work, and identical noneligible routes. Scope conclusions to that
   snapshot.
4. Any subsequent production use needs separate approval. Keep scheduler,
   costs and capacity unchanged. Rollback is omit the trial flag: normal due
   ranking resumes and there is no data or job state to undo.

## Draft-only 12-hour candidate (2026-12-17)

Keep the three distinct, consecutive, zero-output `invalid_target` receipts
within seven days and the bounded reader. Change only the normal cooldown
from 6h to 12h; manual Cypher ranking remains 24h. A newer success, partial
response, rate limit, authentication/authorization, network, parse or provider
error breaks the invalid streak. A skipped attempt does not extend the timer;
the route returns to its original due rank at the exact 12-hour boundary.
No source is deleted, invalidated, added to the registry, or marked observed.

The existing planner already ranks hinted routes last and fills the same
per-provider fairness floor from other approved due routes. Yield extras remain
bounded and exclude hinted routes. If there are not enough alternatives, a
hinted route can still be selected; this is a fairness hint, not a denylist.
This does not introduce a new search provider or guarantee a new vacancy.

The draft adds an **off-by-default** scheduled planner transport:
`JOBSIFT_REPEAT_INVALID_STATIC_REGISTRY_SHA256`. Do not set this repository
variable without separate authorization. If unset, ordinary planning does
not open the history scan. If stale/malformed, ordinary planning continues
with no repeat-invalid query. Only exact, unchanged and unambiguous static
routes under the approved canonical registry pin can be hinted; any overlay
route/alias/collision is excluded. The explicit static-only CLI trial retains
its strict pin validation. No cron timings, cohort completion rules, 300-board
renewal, provider concurrency, delivery, history or freshness rules change.

When a scheduled pin is supplied, the plan artifact
`repeat-invalid-backoff.json` compares ordinary and hinted selection using
the same in-memory state (no second DB read). Inspect hinted routes still
selected, invalid versus other routes displaced, replacements and total
targets; never treat the count of hinted routes as actual checks reclaimed.
No collector performs any new calls as part of the comparison.

### Archived rehearsal (not a live result)

Archive warmup #182 and #183; holdouts #184 and #185. The 70 repeated invalid
routes in both holdouts returned 25 Ashby 404s, 35 Greenhouse board-not-found
responses and 10 Lever 404s. The 12h three-strike policy has sufficient prior
evidence before #185 for exactly 63: 25 Ashby, 28 Greenhouse, 10 Lever. They
are all unchanged static routes, with no admitted-overlay collision in
the #185 archive. No qualifying input records are removed.

| Run | Checks before / after reallocation | Invalid displaced | Approved replacements | Non-invalid checks retained | Shards before / after |
|---|---:|---:|---:|---:|---:|
| #184 | 382 / 382 | 0 | 0 | 312 | 49 / 49 |
| #185 | 434 / 434 | 63 | 63 | 364 | 52 / 52 |

Exact archived parent/selected registry and the committed observation chronology
were replayed against the draft classifier and planner. The archived
individual due/yield ranks are NOT available: the local replay reconstructs
synthetic due/yield inputs consistent with the recorded original selected
set, fairness and extra counts. The result proves displacement capacity
under those inputs, not that the precise replacement employers were what
live planning would choose. Collection-only payload verification from the
preceding replay covered 36 authenticated collector shards and 8,692
complete job records; all removed routes returned zero raw/normalized
records. No extra provider calls, fan-in, delivery, live database, scheduler,
or four-link recheck. Both originals were partial fan-ins; don't claim actual
deliveries or estimated Neon usage from this rehearsal.

Archived run URLs:
- https://github.com/NicoCipher/JobSift/actions/runs/49871364701 (#184)
- https://github.com/NicoCipher/JobSift/actions/runs/49943153775 (#185)

The reference static pin on this draft base is
`7c3ab5dab221b9149ab50424e2224ab610a345f6a8c68d7967363b794551c631`.
This is evidence, not authorization or configuration. Rollback is leave the
variable empty; verify ordinary plan parity before any later approval.
