# Repeat-invalid one-regular-run pilot (draft, disabled)

## Approval boundary

This is a proposal, not activation. Do not dispatch inventory, retry a run,
change its cron/normal limits, alter the 300-board renewal investigation, or
reopen/recheck the four held US links. Do not change any delivery, Europe,
Gemini, release-guard, duplicate, or journal controls. Existing profile
delivery is the only normal delivery path; confirm its held-link protections
before arming. If they cannot be established, leave the pilot off.

After exact revised-head CI passes and approval is obtained, merge ONLY the
reviewed draft with the switch unset. Verify main is the reviewed tree, registry
pin matches, no old broad switch can activate, optional Workable canary is
disabled, and the prior 453-board/1,200-HTTP-request ceilings remain authorized.
Choose the next not-yet-created run number of **Refresh Live Job Inventory** from
the workflow's current run list. Arm repository variable
`JOBSIFT_REPEAT_INVALID_ONCE=<number>:<reviewed main commit SHA>:<canonical static registry SHA256>`.
Never choose a historical run, a logical cohort number or a wildcard. A race,
manual/backup trigger, no due cohort, changed registry, insufficient safe
replacements or excessive ordinary board count consumes the opportunity;
do not retarget or dispatch a make-up run.

### Automatic expiry

Only native `schedule`, `refs/heads/main`, exact workflow run number, reviewed main commit SHA and
attempt 1 qualify. The selected run stores a proof of its run ID, SHA, attempt,
manifest hash, ordered shard quotas and exact displaced/replacement identities.
Workers and persistence check the same proof. Attempt 2 cannot reuse attempt
1's trial artifacts or authorize trial HTTP/persistence. Any later run number
uses the ordinary planner even if the variable was never deleted. Remove the
inert variable after the terminal outcome as housekeeping, not as the protection.

### Budget and selection

Produce ordinary and proposed plans using the same in-memory planner snapshot.
Preserve every ordinary unhinted route, exactly equal total **and per-provider**
target counts, and the existing coverage/approval constraints. Swap off only
unchanged, unambiguous approved static Ashby/Greenhouse/Lever routes with the
existing three consecutive invalid-target rule and 12-hour expiry. Rate limits,
timeouts, server failures, recovery/success, stale pins and admitted/renewed
dynamic routes never qualify as hard-invalid cooldown evidence. Skip pilot if
there would be no swaps or the ordinary count exceeds 453.

The earlier targeted trial's 1,200 HTTPX request ceiling is a hard aggregate
maximum for this pilot; it is not a claim about the unknown HTTP count of a
historical regular run. Allocate that ceiling deterministically across shards
before any collection; no borrowing or retries above allocation. Meter native
HTTPX sends (including redirects/pagination/details) before transport, including
both Workday index and hydration clients. This counts HTTP requests, not
underlying TCP connection attempts. No additional provider/request path.
If a shard exhausts its allocation, fail closed, retain diagnostic receipts,
do not persist an incomplete pilot or mark the cohort complete. A subsequent
normal due run follows normal policy, NOT a second pilot. This risk is why the
test must remain opt-in. There is no guarantee the cap is sufficient for the
live workload; the previous archive did not contain exact HTTP request counts.
Do not increase the ceiling to rescue the pilot.

## Evidence and one report (no extra ATS or Sheet calls)

Archive before two-day artifact retention: refresh plan/manifest,
repeat-invalid-pilot.json, repeat-invalid-backoff.json, per-shard request
receipts, replacement and ordinary shard outputs, fan-in report, and existing
profile delivery log summaries. Verify hashes and run/attempt binding.

1. **Replaced checks**: count exact displaced/replacement identities from proof;
   confirm one-for-one provider and total counts and every displaced identity
   was eligible under the rule. Count replacement routes actually attempted and
   successful separately from planned swaps. Report the actual aggregate charged
   HTTP requests and per-shard caps (max 1,200). Do not infer requests saved from
   board counts.
2. **Replacement-only links**: derive successful replacement memberships from
   the normal shard artifacts; dedupe by job identity, canonical ATS URL and
   existing posting delivery group. Exclude any group or identity also observed
   on an ordinary board in this same run. Fan-in report's **inventory run_id**,
   not GitHub run_id, binds inventory_run_jobs and inventory_target_observations.
3. **Genuinely new**: candidate must be first seen during this collection,
   not previously known by source identity, canonical URL or delivery group.
   Read the exact small candidate set's metadata from jobs (first_seen_at,
   lifecycle, canonical_url, source identity), job_identity_ledger (including
   pruned identities), posting_delivery_groups, group_deliveries, historical_job_links
   and destination_observed_links. Check pre-collection history across both
   Cypher destinations; reject previously observed/delivered/historical/reposted
   or ambiguous identity. Separately exclude the existing four held candidates
   and their equivalent identities/groups using the existing held manifest;
   never fetch their employer pages. If the held manifest isn't available,
   do not claim a final attribution figure.
4. **Verified**: employer payload from this successful regular collection must
   prove open status, direct approved ATS application link, qualifying software
   role, fully remote regional eligibility and original posting time within
   72 hours at normal verification; unknown dates/reposts cannot count. For
   Greenhouse require first_published; for Lever require reliable original
   createdAt with no contrary/repost evidence. Ashby publishedAt alone is not
   sufficient if original publication is uncertain. Use the archived normalized
   evidence and exact current strict profile rules, not title/region guesses.
   Require strong_match and normal selectable disposition (selected_representative
   or outside_quota) in daily_batch_candidates for a batch newly assembled by
   this run's logged profile result, never a resumed pre-run batch.
   Missing matching/identity/age evidence => exclude; if a profile did not
   evaluate a fresh batch, report unmeasured for that profile rather than zero.
5. **Delivered** (separate): intersect the verified group set with newly created
   daily_batch_items and daily_batches for this run, only status delivered and
   non-null export_after_sha256 (existing readback journal). No extra writes or
   Sheet readback. Keep US and Europe distinct, count overlapping groups once.
   If geographic evidence admits both, report overlap rather than double-count.
   Only claim a confirmed zero if the relevant evidence is complete. For
   unavailable/held/failed profiles report unmeasured, not zero.

Use existing artifacts first. Any supplementary production metadata query is
read-only, bounded to exact replacement candidate IDs and exact batch IDs;
retrieve no descriptions, full inventory, or unrelated history. Check transfer
headroom (>=1 GB remains free, including a safe bound for the metadata query);
if unavailable, stop reporting at verified artifact evidence and mark the final
history/delivery metric unmeasured. No extra live inventory or four-link recheck.

Report: normal run number and attempt, ordinary/trial board totals, displaced
by provider, attempted/successful replacement boards, temporary failures left
eligible, request cap/charged requests, genuinely new verified US/EU links,
overlap, confirmed newly delivered, unverified/duplicate/history exclusions,
expiry outcome. Historical replay #184: 0 swaps, 382 checks. #185: 63 swaps,
434 checks (25 Ashby, 28 Greenhouse, 10 Lever), no normalized jobs removed.
The replay did not query replacements so it cannot measure live yield.

## Local regression

`tests/test_repeat_invalid_pilot.py` exercises binding, stale/reused proof,
mock HTTP redirect, concurrent request debit, aggregate board/request caps,
complete receipts and exhausted/missing receipts.
`tests/test_repeat_invalid_static_scope.py` verifies actual SQLite planning on
a synthetic invalid route, ordinary healthy selections, and byte-identical
ordinary plan/registry/manifest on the following run. Existing historical
static-scope tests cover dynamic overlays, temporary and invalid outcomes.
All tests are isolated; no production database, ATS or sheet access.
