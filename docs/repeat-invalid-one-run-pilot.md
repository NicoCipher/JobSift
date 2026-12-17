# One regular Ashby request-credit pilot — draft/off

## Approval boundary

Only prepare the draft and CI. Do not dispatch, retry, change cron/normal
provider limits, alter the 300-board renewal investigation, or reopen/recheck
the four held links. Do not modify delivery, Europe, Gemini, release guards,
duplicates, or journal controls. Verify existing held-link protections before
arming; if they cannot be established, leave the pilot off. The live switch
must never be set during draft review.

## One use

After an explicit release decision and exact-head CI, merge only the reviewed
draft with the switch unset. Confirm main and canonical static registry pin.
Bind repository variable `JOBSIFT_REPEAT_INVALID_ONCE` to the next
not-yet-created native scheduled **Refresh Live Job Inventory** workflow run:

`<workflow run number>:<reviewed main commit SHA>:<canonical static registry SHA256>`

The proof records the exact GitHub run ID, run number, attempt, main SHA,
manifest hash, displaced and replacement board IDs, and exact per-shard route
credits. Only native schedule, main, exact number/SHA, attempt 1 qualify.
Neither a manual nor backup trigger nor a retry can use the pilot. A retry
cannot reuse trial collection/fan-in artifacts; a later number uses the
ordinary plan even if the variable is still present. If the designated run
does not plan or doesn't qualify, the opportunity expires; never retarget.
The optional Workable canary must be off before arming.

## Credit-neutral selection and collection

First construct the ordinary plan with original limits. Read pilot history
only for ordinary-selected, unchanged, unambiguous approved static Ashby
routes after the budget gate passes. Apply the same three distinct committed
zero-output invalid-target receipts, 12-hour cooldown, no recent success or
temporary failure, and timestamp validation. Only exact currently approved active Ashby routes in the existing effective
registry may be replacements (including already health-admitted overlay routes).
No pilot admissions, ambiguous aliases, other providers, or new discovery.
The stricter unchanged static scope applies to displaced invalid routes. Preserve every ordinary route
except the confirmed invalid Ashby routes swapped and exactly equal total and
provider counts; if that cannot be proven, run the ordinary plan. Neither 453
nor 1,200 is applied to the regular run; the latter was an unrelated targeted
trial ceiling. No regular limit, concurrency, or retry policy changes.

One skipped board earns exactly one replacement HTTP request credit, bound to
that replacement route and shard. Install a separate Ashby HTTPX client only
for that route (same timeout and User-Agent, explicit retries=0,
follow_redirects=False, no inherited proxy transport). Debit BEFORE the
transport including failed connections/timeouts and HTTP error responses.
Repeated sends are refused before transport; redirects and connection retries
cannot bypass the debit. Ordinary Ashby and every other provider keep their
original client. A failed replacement still spends the credit; no borrowing,
retry or reassignment. Complete receipts must name all exact charged routes;
an exhausted/missing receipt stops trial persistence. All ordinary workers also
validate the run/attempt proof, but need no credit receipt.

## Neon reserve — fail closed

Read-only management metadata for project `withered-sound-28731894` and org
`org-bold-cake-51406437` must confirm actual transfer freshness, current-period
5,000,000,000-byte allowance, and at least 1,000,000,000 bytes remaining
**after** a separately supported ordinary-run and concurrent-traffic allowance
and upper estimates for both extra reads. No SQL to obtain management usage.
The draft does not change production usage settings or plan. The metadata
update timestamp alone does NOT establish telemetry freshness.

Arming also requires `JOBSIFT_REPEAT_INVALID_BUDGET` JSON with the exact same
spec; fields: `project_id`, `org_id`, `limit_bytes`,
`data_transfer_bytes`, `period_start`, `period_end`, `captured_at`,
`metadata_updated_at`, `telemetry_confirmed` (true only with real evidence),
`ordinary_allowance_bytes` (positive evidence-backed remaining ordinary and
concurrent traffic allowance). All timestamps UTC-aware ISO format. The code
rejects missing, stale (capture >15 min or metadata >30 min), wrong project,
wrong spec, invalid period, reserve breach or unknown telemetry. If the query
fails, exceeds the result limit or no safe swap exists, do ordinary planning.
No separate production run or checking the same failed board again.

Additional planning history: one server-side JSON result <=1,000,000 bytes
(257 rows maximum per exact route, no full job payloads). Inputs <=100,000
bytes, reserve 2,000,000 bytes for response, query parameters, transmission and
protocol overhead. The bounded reporting query below has the same independent
allowance. Total extra read allowance 4,000,000 bytes; 1 MB SQL response cap
per query is enforced, 2 MB each is a conservative wire estimate, not a measured
Neon meter or guarantee against concurrent traffic. No additional ordinary
reads, full payload transfer or quota upgrade.

Latest read-only snapshot observed during preparation: 3,993,565,368 bytes
used, 2026-12-01 to 2027-01-01, metadata updated 2026-12-17 00:47:16 UTC.
Only 6,434,632 bytes above reserved 1 GB on a 5 GB decimal allowance, before
ordinary/concurrent traffic; minus the extra-read allowance leaves 2,434,632.
This stale counter is NOT sufficient to arm. No activation until fresh reliable
usage and adequate ordinary-work allowance are available.

## Reporting once, from existing run outputs

The persistence gate logs exact swaps, charged credit total, each replacement
board's status and normalized job count, and replacement-only candidate totals;
verified-new is deliberately null until proof exists. Archive the plan,
manifest, receipts, shard outputs, fan-in report and normal profile log before
artifact expiration. No additional ATS requests or Sheets actions.

After the run, use `python -m job_scout.pilot_attribution --plan-dir refresh-plan
--shards shard-artifacts --receipts pilot-budget --fan-in refresh-result/report.json
--evidence-input pilot-report-input.json` once with the existing artifacts.
Input JSON must identify `github_run_id`, `batches` (US and/or Europe -> exact
normal profile's newly evaluated batch ID from the run log), and `held` (all
four existing held identities, each job_id, canonical_url, and group_id where
known). Use existing held evidence only, never recheck. Do not identify a
region by guessing a job's location. A skipped/paused profile or recovered old
batch is unmeasured, not zero. The program first validates receipt, collection
and fan-in artifact hashes and excludes exact ordinary-board duplicates. Only
freshly captured post-run management metadata in
`JOBSIFT_REPEAT_INVALID_REPORT_BUDGET` permits the supplementary read (same
spec, fresh timestamp, same reserve; still include a positive supported
remaining ordinary/concurrent allowance). Otherwise report artifact counts
only with verified-new unmeasured.

The single bounded read-only SQL transaction uses <=500 exact replacement job
IDs from the successful replacement artifacts, exact logged new batch IDs,
and no descriptions/full inventory. Reject held IDs/URLs before querying,
held group aliases (require the four existing group IDs; if unavailable, leave verified-new unmeasured without looking up held links), historical or earlier-known identities, group duplicates,
ordinary-board group overlaps, non-strong matches, nonselectable dispositions,
closed/unverified postings, and candidates without matching employer original
publication proof inside the 72-hour window. A recent Ashby publishedAt alone
is not original proof. Require a new ordinary batch and existing strict
matching and proof; exclude uncertain evidence. Report confirmed counts per
US/Europe and unique groups across both, separately confirmed delivered via
existing status and readback journal (no additional reads of Sheets).
A partial or missing evidence set yields a conservative confirmed lower bound,
not a claim that all fresh jobs have been counted; if no qualifying batch
evidence is available, leave the number unmeasured. Do not relax freshness,
ATS, region or matching criteria to improve the count.

Historical replay #184: 0 swaps, 382 checks. #185: 63 invalid swaps across all
prior tested providers, including **25 Ashby**, 434 checks; no qualifying input
jobs removed. The first pilot is Ashby only. Actual credit count depends on
the live ordinary plan, fresh evidence and approved alternatives, not a
guarantee of 25. The reconstructed #185 planner retained 434 total checks, 172 Ashby, selected 25 approved unambiguous replacements (13 pinned static, 12 already health-admitted), removed zero raw or normalized postings, and retained 52 shards. #184 retained 49 shards. Scheduling state was reconstructed to match the archived selected identities and provider counts; this was not a byte-identical full live-state replay. The replay did not fetch replacements.

## Regression

Local mock transports verify retries=0, no redirect follow, charged failure,
no duplicate send and ordinary clients untouched. Planner fixtures verify
exact Ashby swap, temporary failure eligible, same ordinary limits and
byte-identical next ordinary plan. PostgreSQL disposable tests exercise
bounded history and report SQL. Attribution fixtures exercise the original
72-hour cutoff, old/held/ordinary/duplicate suppression and unavailable
profiles. No live ATS, Neon SQL, Sheet or scheduler work in testing.
