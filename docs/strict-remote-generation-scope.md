# Hold stale generations when strict remote policy changes

This is a proposed rollout prerequisite, not an active policy, migration, or
publication command. Existing automatic and manual behavior stays unchanged
unless an operator explicitly binds the one strict US profile.

## Bind the policy before recovery

Require an exact registered `(client_id, destination_id, sourcing_plan_id)`
and an independently attested authority kind for this profile. Resolve it before
any mutating repository startup, link import, stale cleanup, selection edit,
prepare, or append. Do not derive this binding from a frozen batch or from the
presence of `JOBSIFT_PLAN_DIR`.

- **Managed:** Require the exact current operator-client row, verify its client,
  destination, plan, revision and canonical brief SHA, and require the strict
  attendance option in that model. A missing row, invalid data, lookup failure
  or changed binding stops here. No file fallback.
- **File:** Require an explicit file-backed binding, successful absence of a
  managed override, the exact resolved plan and expected file revision. Read
  and hash the same brief bytes used for parsing; require its strict attendance
  option. More than one plan, an unreadable source, or an unexpected managed
  row stops here rather than selecting the other authority.

Use the existing file revision stem/raw SHA and managed revision/canonical SHA
conventions. Require the unresolved request's destination (including registration
fingerprint), revision ID, brief SHA, and match scope to agree with the resolved
registered profile and scoped evidence; a legacy missing value is unknown. A
batch has no explicit sourcing-plan field, so don't fabricate old plan evidence
from a mutable profile. A current plan and verified match scope are required to
prove an authorized generation. Keep managed revisions/publishing serialized,
or recheck the binding at the final generation lock; do not assume that checking
once covers a concurrent operator update.

## Read-only hold, or exact commit-only reconciliation

Existing `recover_unresolved` can delete failed unjournaled batches. Use a
read-only peek with the same ordering and predicate, including stale unjournaled
failures; select before cleanup. The ordinary Neon repository constructor can
repair legacy delivery groups. A strict hold must use a verified read-only
backend path, as the batch review code does; merely issuing a SELECT after
repository startup is not a no-write guarantee.

For a frozen generation whose current scope differs or cannot be established:
- No journal, missing or equal pre/post digests, changed registration, zero
  selected rows, a pre-image, an unexpected image, read failure, or generation
  race: report `strict_pending_scope_hold`; do not write the Sheet or database,
  discard, reprepare, edit selection, or import other observed links.
- Only a registered Sheet with exact generation, known distinct before/after
  digests and an exact after-image qualifies for commit-only reconciliation.
  Recheck under the existing generation lock immediately before committing.
  Reuse the delivery-group and export idempotency records. Supply no usable
  publisher and disallow creating or changing the journal. On any failure,
  roll back; never route through `store.fail()` in the strict recovery mode.
  This is the sole allowed database write for a mismatched old scope; it
  recognizes a proved previous append, not permission to send again.
- Return after reconciling that generation. Later normal strict runs can use
  the unchanged preparation pipeline after authoritative binding and scoped
  previous-state checks. A hold intentionally does not clear the old batch.

Put the gate before `reconcile_destination_sheet` in profile automation and
before any ordinal removal in manual `release-selection`. Direct
`release-batch` and legacy `live_runner` must share the same deny rule (or be
explicitly blocked for this destination until wired). The generic batch release
normally denies registered profile-attributed batches; retain that guard.
The existing reconcile-only path must remain unchanged for unrelated degraded
runs. No widening to other customers, ATS providers, dates, or regions.

## Disposable acceptance cases before enabling

1. Cold start, exact bound managed revision (or explicitly bound fixture file),
   no pending generation: first new generation uses the strict brief. Unknown
   or unexpected managed/file authority aborts before Sheet calls or observable
   database writes, including startup legacy repair.
2. Prepared old, missing revision/digest, stale failed unpublished, and
   journal pre-image/unexpected image: unchanged batch/journal counters,
   zero append, no receipt or observed-link changes, no replacement.
3. Exact after-image, distinct valid journal, one already-sent record:
   reconcile once under lock; zero append calls; rerun leaves one delivery
   and one export. Fake a changed generation/Sheet between preflight and
   locked check, then fake gateway and commit failures. All must leave
   original pending generation and journal untouched.
4. Exercise normal automated, degraded automated, legacy, manual
   release-batch and manual release-selection entrypoints against the same
   fixture, including an ordinal edit that must not happen. Verify
   unrelated profiles and flag-off startup behavior unchanged.
5. Rehearse with SQLite and Postgres disposable fixtures, including the
   strict no-writes cold-start proof with legacy repair-needed rows.
   No production rerun or publication is necessary for the rehearsal.

## What the archives actually prove

Delivery workflow jobs 150617262386, 151086227295 and 151402340683
(report runs #176, #178 and #179) each expose the same public profile
control identity. #179 invokes the profile delivery runner with the
default plan directory. These outcomes do not expose source kind,
plan ID, immutable brief revision, brief SHA, or match-scope ID;
they therefore do not prove which policy or authority the live
profile is using. Discovery #198 is not a delivery run. Before
activation, obtain the authoritative binding via a narrowly scoped,
separately approved read-only evidence path. Do not infer a policy
from the plan directory, an active workflow, or a delivered batch ID.
