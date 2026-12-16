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

The manual review entry rejects a GitHub workflow_dispatch event unless
the trusted host also verifies the exact original plan artifact. A timer
backup can use workflow_dispatch but selects the scheduled workflow path.
The host needs the GitHub-authenticated artifact ID, original run and
attempt, verified archive hash and exact schedule.json bytes from that
archive. A missing, ambiguous, expired or changed artifact holds the run.
The manual schedule format is checked against the same cohort and bound to
the signed review reference. This is not a runtime host or live rollout;
the artifact lookup, authentication and read-only claim transport still
have to be installed separately.
