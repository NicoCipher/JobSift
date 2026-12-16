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
