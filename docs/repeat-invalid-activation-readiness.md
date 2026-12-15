# Repeat-invalid planner: activation readiness remains held

The static #154 replay reported three separate archived attempts each for 62
then-approved routes (20 Ashby, 33 Greenhouse, 9 Lever). That did not measure
the live overlay or prove that all 62 routes would otherwise win slots. The
existing PostgreSQL test already covers same-provider displacement, an
unchanged slot count and observations, the exact six-hour stop, and malformed
start handling. Existing SQLite controls cover newer success, partial and
throttle, and replayed attempts. This evidence does not call the providers.

Three additional disposable PostgreSQL controls test the real planner input:
the exact seven-day start boundary; admission overlay vs a discovered but
unapproved target; and the fail-open readiness gap below.

- The CLI's only transport is `plan --defer-repeated-invalid-targets`. The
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
