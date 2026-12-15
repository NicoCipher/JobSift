# Post-cutover inventory proof (offline regression)

The first review after a client/destination cutover needs an independently
authorized observation that began after the cutover, not just a fresh matching
timestamp. This is separate from original posting age, role eligibility, the
writer quarantine, and permission to deliver. This fixture never opens or
publishes a client review.

## What the native path proves

The refresh workflow plans a rotating cohort, collects one artifact per shard,
and calls `persist_shard_artifacts`. Native fan-in reparses and hash-validates each
artifact, checks exact manifest shard/target coverage, checks normalized provider,
board and posting identity, and derives its run ID from registry ID, manifest
hash, artifact-set hash, retention policy and invalidations (plus a deferral
suffix if applicable). It atomically persists target observations, job membership,
and terminal status through `InventoryRunStore.persist_jobs_and_finish`.
`inventory_runs.started_at` is the earliest shard start; its `completed_at` is
the persistence time, not the end of collection. The report carries both
collection bounds. The report's `replayed` flag distinguishes a completed-run
replay, not every recovery of an already existing running receipt.

A durable success row alone cannot prove this chain. The row does not store an
artifact, manifest or registry digest, GitHub attempt, cutover request, client,
destination, approval identity, or a consumed marker. The refresh cohort in a
registry ID is convention, not an independently authenticated request binding.
Membership can be pruned while the count remains. The existing schedule-complete
step can mark an HPE-deferred partial cohort complete; its complete marker is not
this proof. The ordinary delivery resolver can evaluate unchanged retained jobs
under a new scope/time, as the disposable #171 exercise demonstrates. Both
ordinary fresh evaluation and a post-cutover persistence time are insufficient.

## Rehearsal contract

`pytest -q tests/test_post_cutover_inventory_proof.py` exercises the real refresh
planner, synthetic collectors, native artifact validator/fan-in, and committed
local SQLite store. An offline approval reference binds the exact client,
destination, cutover, request, logical cohort, window, registered sources,
native policy and report digest. The verifier requires that reference to be
independently pinned, plus the original artifacts and the exact committed
run/observations/memberships snapshot. It recomputes native v1 run identity and
the artifact digest; collection and all target starts must be strictly after
cutoff. No partial, failed, paused/deferred, or cached evaluation can qualify.
The candidate's target and job ID must occur in both authentic artifact coverage
and the run's durable membership. Missing shards, malformed or uncommitted
evidence, ambiguous membership, a prior request/run/reference, or a consumed
artifact set fails closed. A retention-policy change can give the same artifact
set a different native run ID, so artifact-set reuse is checked separately.

The reference pin, source authority, coherent committed snapshot, and consumed
state are trust inputs in the fixture, not authenticated by this module. Do not
construct them from a candidate-supplied report or equivalent strings. A production
implementation would need a durable one-time writer to issue the authorization,
bind the authenticated workflow attempt and scope to its native evidence, and
advance the exact first review generation atomically. It would also need to
define retention of proof after job membership pruning. A candidate rehearsal
receipt is not evidence of original publication, detailed job data fetched
anew, current apply eligibility, or the absence of an older runner. It cannot
consume, prepare, dispatch, activate, or deliver anything. No operational data
or external provider calls are used.
