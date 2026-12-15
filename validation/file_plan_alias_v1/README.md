# Dormant file-plan alias rehearsal

The alias changes only the plan ID; both manifests point to the same brief.
No profile, workflow, managed row, destination, or existing brief is changed.
Do not use the alias as a new workflow or approval to send. The one brief must
not be modified in place as part of this plan-ID-only rehearsal.

## What is preserved, and what is not

The same client and destination preserve the public profile handle, destination
configuration hash, daily quota accounting, delivered-group/history suppression,
and existing batches and journals. The unchanged brief bytes preserve the brief
revision, SHA and match scope. The plan ID changes the evidence scope,
evaluation ID and run idempotency key. Even a previously processed retained
snapshot can therefore produce a new preparation under the alias. Do not
replay a cached scope after changing the binding.

The release gate compares the frozen profile/destination/brief scope, not the
plan ID on the old request. A still-comparable pending generation will not
become stale just because the plan ID changes. A genuinely stale pending batch
holds; existing exact after-image recovery can reconcile the original
generation without another append. There is no migration or disposal of batch
or journal state here.

## Preconditions for a separately approved change

- Serialize with delivery mutations and obtain zero unresolved generations
  under the same lock as an exact compare-and-set of the old target profile's
  plan binding; refuse on any change. The existing general profile setter
  does not provide this cutover precondition. Supply a separately reviewed
  guarded operation if needed. Leave competing clients and all Sheet
  registrations untouched.
- Keep first use review-only against a fresh inventory observation, not the
  already-processed cached scope. Recheck client/destination/control identity,
  registration, settings, quota and history first. No first automatic send.
- Strict criteria and the exact strict binding are separate changes. Because
  both plan manifests reference one brief, do not turn the shared file on
  without reviewing all readers. If exact-profile-only criteria are required,
  approve an authority change that is isolated to that profile before turning
  on the release binding. Do not change matching flags in this alias PR.
- If pending state changes, stop. Preserve the generation and reconcile only
  when the existing exact after-image proof permits it, never by appending
  again or deleting history.
