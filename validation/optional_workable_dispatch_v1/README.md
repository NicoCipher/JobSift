# Workable replacement dispatch (offline only)

This candidate has no workflow, CLI, environment, runtime caller, or
issuer. The test supplies a synthetic signer and the existing disposable
Postgres reservation. Explicit default mode forwards the real standalone
result unchanged. Reserved mode is never a fallback or a second step: it
requires an authenticated exact core cohort/run/reference, pinned board
and policy, and current validity window. The adapter must return the exact
committed route; invalid, stale, mismatched, absent, or ambiguous authority
does not invoke standalone. Claim expiry while waiting also denies the
provider request. Exact claim completion stays with the existing ledger.

A real deployment must replace the standalone workflow instruction, not
append this one. The standalone CLI can still be invoked directly; it does
not consult this fixture and cannot be fenced by an importable function.
For a non-bypassing cutover, inventory and disable every old invocation,
drain in-flight runs, and bind the single replacement to an authenticated
issuer and committed claim adapter. A failed read must never be converted
into a choice of standalone mode. Trusted expected scope and mode must be
chosen before any read whose failure can hold the run.

Only mocked transport and disposable loopback Postgres are used. No role,
migration, issuer, configuration, workflow, pending publication, real
provider, or Breezy connection is introduced.
