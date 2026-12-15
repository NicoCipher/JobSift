# Shared optional ATS slot: current-main compatibility proof

This is a disposable compatibility check, not an adapter or deployment.
The native workflow is unchanged: one standalone Workable collection step
may run after freshly completed authoritative core fan-in, before the
existing delivery step. Do **not** add Breezy as a second step.

## Verified blockers

- **No shared persistence in the native bootstrap.** The existing
  loopback PostgreSQL fixture installs the same checked-in schema and exposes
  core inventory and schedule state, but no `optional_ats_attempts` table,
  reserve RPC or complete RPC. This does not say what is installed in any
  live database; none was inspected.
- **A scheduler completion marker is not an inventory reference.** The
  test persists a real, complete fan-in from synthetic collectors and then
  reads its schedule marker. That marker passes the existing Workable
  shape check but contains no native run ID, manifest digest or artifact
  digest. Do not use the mutable cohort watermark plus caller-supplied
  JSON alone to grant a new reservation.
- **The native Workable runner cannot consume an exact reservation.** Its
  standalone API chooses a board from the cohort. With a mock provider,
  the proof shows the native call collects and durably persists the
  deterministic board, not another otherwise approved reserved board.
  Its result does not include the cohort field the shared coordinator
  requires. The successful synthetic collection has no original date;
  success is collection evidence, not job eligibility or publication.
- **Breezy cannot enter current native fan-in.** The current production
  target model rejects it. Old #142 changes the production registry types,
  persistence adapters, runners and publishing policy together.
  Its reservation SQL was a disposable candidate, not a deployed migration.
  The candidate checks exact provider/board on completion, but does not bind
  the optional observation to the reservation's start or exact native core
  report. An earlier complete observation cannot be adequate merely because
  its run/plan strings match the same cohort and route. The SQLite shadow
  reservation is a fixture, not deployable authority.

## Staged compatibility path

1. Review and rehearse the durable reservation/receipt contract first,
   separately from provider changes. Grant at most one reservation per
   verified exact committed core run and cohort before making any provider
   request. Make an uncertain claim or response consume the slot without
   invoking a second provider. Confirm only a new, exact one-board native
   success bound to the reservation and its authorized source evidence;
   no partial, cross-board or prior run.
2. Give Workable a narrow reserved-board entry point and rehearse it with
   existing Workable collection only. Substitute one mutually exclusive
   adapter for the current standalone invocation, rather than adding a
   second call or falling back to standalone once shared mode was selected.
   Start with collection-only. Leave the underlying core scheduler and
   authoritative fan-in semantics unchanged.
3. Review Breezy collection in a separate scope. Its exact board approval,
   freshness, remote location, working direct apply link and duplicate
   rules must pass independently. Adding Breezy to a registry must not
   implicitly open publication; the current provider-specific publisher
   guard is Workable-only. Enable at most one explicitly selected provider
   in the shared optional slot after compatibility, authorization and
   rollback are reviewed entirely separately.

The coordinator from #158 remains a dormant, no-fallback contract.
This check uses mocked HTTP, synthetic local SQLite and the existing
disposable loopback PostgreSQL fixture only. It adds no migration, runtime
caller, policy flag, workflow invocation or production source.
