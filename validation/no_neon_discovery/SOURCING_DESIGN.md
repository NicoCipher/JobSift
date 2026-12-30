# Shared sourcing, separate delivery

The target for each supported ATS is the same: discover employer boards,
check which are usable, collect eligible jobs and spend more checks on boards
with verified yield. This is a proposed isolated source lane, not a deployed
schedule or production source-admission change.

- **Board intake:** Add a company on a supported provider by supplying a canonical
  board link and verifying its public feed. New boards start in exploration, not
  with earned priority. A wholly new provider adds one adapter and contract tests;
  it does not get its own scheduler, matching rules or delivery queue.
- **One sourcing cycle:** Discovery and the collectors share one worst-case
  request ceiling. A reservation covers discovery separately and uses each adapter's
  actual per-board limit for collection. Every source keeps its own cap and an
  exploration opportunity. For each board, fetch the listing once; inspect
  promising records only when the provider needs a detail request. The HTTP meter,
  not this planner alone, must enforce the ceiling.
- **Compact history:** Keep board identity, cooldown, request counts and verified
  job identity only. Do not store page HTML, descriptions or review-only leads as
  yield evidence. Reuse matching and original-date verification; a reset date
  is not a new job. History handed between runners must come from a verified
  successful run of the same approved workflow. The current artifact check uses
  synthetic evidence within one CI run, not real cross-run state.
- **Separate delivery:** Sourcing cannot write to Neon or Sheets in this lane.
  The existing destination, history, duplicate checks, budget guard and delivery
  journal remain the only path for release. Collection success does not authorize
  a write or loosen original-publication requirements.

Measure actual requests, bytes and elapsed time, plus unique verified eligible
jobs per 100 requests and newly verified boards. Compare the same time window,
profile and candidate set. The synthetic request test shows a shared ceiling,
not production savings or provider readiness.
