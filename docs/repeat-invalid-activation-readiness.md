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
- The query filters and ranks textual `completed_at` before parsing it. A
  newer committed target attempt whose completion sorts below the textual
  lower bound can disappear. Then three older invalid attempts can still
  trigger a hint despite a contradictory newer receipt. The synthetic
  fixture proves this using a newer throttle and marks the result as an
  activation blocker, not a desirable behavior. A canonical, valid throttle
  disables the hint. Malformed timestamps or ambiguous order should fail
  closed for just the affected route.

No provider, live DB, Sheet or workflow was used. No flags, budgets, routes,
jobs, invalidation, cron or production code are changed.

## Before even proposing activation

1. Repair/verify recent receipt provenance and chronological ordering. A
   missing or malformed completion that could be newer must withhold the
   hint for that exact route without affecting healthy peers. Test on
   PostgreSQL, including interrupted and replayed evidence.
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
