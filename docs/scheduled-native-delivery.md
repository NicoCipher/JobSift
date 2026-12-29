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
  `other_outstanding_bytes`, an upper bound on all other unreported and concurrent
  usage throughout the policy window. Revoke the selector if that ceases to hold.

## Accounting and acceptance

Require an active Free plan, a 4,000,000,000-byte provider cap and current
project observation. Preserve 1,000,000,000 bytes of the free allowance.
The admission sum includes reported usage, the signed outside bound, a 50 MB
margin and 1 MB per elapsed UTC slot this month including this hour. This
conservatively double-counts reported slots and counts skipped slots. It can
stop early. Each admitted operation gets one physical connection with a 1 MB
wire limit, at most two employer requests and at most one row. Transport counts
and provider billing observations are separate measurements.

The neutral immutable tag records only that an hour was claimed. It cannot
confirm delivery. The existing writer must reconcile the generation, compare
both journal digests with Sheet readback and replay with zero new appends.
After separately approved activation, verify the qualifying link and description,
journal, one row and zero replay appends, then observe ordinary scheduled operation.
On uncertainty hold the selector off and reconcile the existing generation.
Never delete a claim, retry an ambiguous write or bypass the managed writer.
