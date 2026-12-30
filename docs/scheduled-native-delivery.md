# Scheduled delivery review

The existing inventory workflow keeps its two hourly wakeups. Delivery is off by default.
When selected, scheduled delivery replaces automatic source-only work and suppresses
the legacy planner. Explicit manual source-only requests stay source-only. Backup
dispatches cannot publish. No workflow input can supply an employer or a destination.

## Owner controls

Keep the feature off until the owner authorizes setup and an acceptance run.
Use the existing US file registration, active automatic profile and verified Sheet
with the description column. This version covers one registered Ashby board.
It never upgrades a review profile or enables another provider. It uses the
existing native verifier, preparation, counted connection and managed writer.

The protected main-only environment is named `jobsift-standing-delivery`.
It needs the existing database, meter, Google, strict registration and journal
App bindings under the step names in the workflow. Keep the signing key offline.
Pin the owner Ed25519 public key as raw hex in `JOBSIFT_DELIVERY_OWNER_PUBLIC_KEY`.
The repository-level selector `JOBSIFT_SCHEDULED_DELIVERY` defaults off.
The repository-level `JOBSIFT_DELIVERY_HEAD` and signed head must match the
reviewed main commit. A changed head requires review and renewal. Guard and
recurring journal flags must both remain enabled.

Sign the exact UTF-8 bytes of the private JSON policy in `JOBSIFT_DELIVERY_POLICY`.
Store the detached signature as hex in `JOBSIFT_DELIVERY_SIGNATURE`.
The offline test helper `signed_env` illustrates the schema with a disposable key.
Never use test values as deployment configuration.

- Use purpose `jobsift-scheduled-native-v1`, the exact workflow path, reviewed
  head, UTC validity window, organization and project IDs.
- Pin the existing binding digest, upstream IP digest and Google principal digest.
  The intent contains the fields of `DirectNativePilotApproval` except the two
  timestamps. The runner derives those from the verified hour and validity window.
- Include complete owner-reviewed creation and immutability rules in that order
  for `refs/tags/jobsift-neon-hour-*` in the existing quota journal, including
  IDs, bypass actors and update timestamps. Only the verified writer App can
  create a tag. No update or deletion bypass is allowed. Existing pilot tags
  and rules remain separate. A rule change or ambiguous create holds the run.
- Sign `exclusive_budget` only if every other consumer is held or covered by
  `other_outstanding_bytes`, a bound on all outside transfers since the checkpoint,
  including reported, pending and concurrent usage throughout the policy window.
  This prevents outside meter growth from releasing scheduled capacity.
- Sign a UTC hour boundary in `reconciled_before` and the verified cumulative
  `reconciled_used_bytes` through that boundary. The boundary must be at or before policy activation. All earlier reservations must
  be settled or covered by the outside bound. Never advance this checkpoint
  based on elapsed time. A new billing month starts at zero. Revoke the selector if that ceases to hold.

## Accounting and acceptance

Require an active Free plan, a 4,000,000,000-byte provider cap and current
project observation. Preserve 1,000,000,000 bytes of the free allowance.
Read the complete current-month immutable claims under the existing mutex.
Count only actual claims since the checkpoint at their full 1 MB ceiling.
Skipped hours cost zero. Retain ambiguous attempts. Use the higher of the
provider reading and the checkpoint plus these reservations, then add
the signed outside bound, the 50 MB margin and this operation once.
Missing or paginated evidence blocks admission. Each admitted operation gets one physical connection with a 1 MB
wire limit, at most two employer requests and at most one row. Transport counts
and provider billing observations are separate measurements.

The neutral immutable tag records only that an hour was claimed. It cannot
confirm delivery. The existing writer must reconcile the generation, compare
both journal digests with Sheet readback and replay with zero new appends.
After separately approved activation, verify the qualifying link and description,
journal, one row and zero replay appends, then observe ordinary scheduled operation.
On uncertainty hold the selector off and reconcile the existing generation.
Never delete a claim, retry an ambiguous write or bypass the managed writer.

## Guarded board discovery and managed verification

Public discovery is separately opt-in. With the transfer guard on, a first
scheduled run on main can use the existing Common Crawl and health probes in
disposable SQLite when JOBSIFT_BOARD_DISCOVERY_HEAD matches the exact checked-out
commit and scheduled publication is off. No credentials are needed. Existing
manual, publication and unpinned paths retain their admission checks. The
eight-hour offset advances the search even without a persistent cursor.
Only healthy targets and their evidence are exported. Incomplete discovery
fails before export. This snapshot is an observation, not an employer grant or
a database update. It is not yet consumed by the scheduled writer.

The managed recurring verifier can prepare an Ashby board result for an
already automatic profile under a current standing publication and distinct
board authorization. It rechecks both before each request and before preparation.
A search observation for Ashby blocks the fallback, including a negative one.
The source-only runtime still has no publication authority.

Do not enable the full rollout based on these fixtures. The file-bound
scheduled entry point still covers one Ashby board. The managed automatic
path and the source-only search runtime are separate. Compact Lever and
SmartRecruiters preparation remains review-only. Greenhouse and Workday
still need a supported automatic proof handoff. No production profile is
changed by this patch.

For private managed employer boards, an automatic grant must match the
registered automatic profile, its exact publication policy, the current
ownership, terms and egress review, and a separate standing publication
approval. Recheck the employer through the final write. A review-mode
grant alone never authorizes publication. Overlapping board and index
observations share the existing request and database lease limits.
