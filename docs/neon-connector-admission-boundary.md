# Prospective Postgres connection boundary — no production authority

This isolated code-only change centralizes six existing Python PostgreSQL
connection sites, preserving the raw driver, parameters and transaction
semantics when the default guard is off. No workflow, scheduler, secret,
connection target, data, budget, or deployment settings are changed.
There is no provider usage request, database mutation, or new persistent state.

| Connector site | Existing consumption |
|---|---|
| repository | Factory and direct PostgresRepository construction (including initialized-only), subsequent read and write operations, inventory, sourcing, delivery, operator snapshots and maintenance |
| batch_review | Exact prepared batch read-only review |
| strict_review | Strict-release repeatable-read verification |
| read_service | Optional loopback trusted-development read-only service |
| operator_health | Backend database connectivity check |
| pilot_attribution | Bounded post-run pilot attribution (existing pilot-specific allowance still checked) |

`JOBSIFT_NEON_TRANSFER_GUARD` is an **unconfigured prospective** flag:
absent or exactly `false` retains the legacy connector. Exactly `true` without
a scoped controlled connector holds before the driver call. Unrecognized values
also hold. A guard-enabled operation cannot use the existing injected health
test connector as a fallback. The scoped adapter is never installed by the
normal entrypoints; injecting a callable is not proof of authentication.
No process, workflow or settings have been enabled. Legacy operation is
still subject to the owner's existing pause and prior release restrictions.

The adapter must independently consume a durable whole-operation reservation
before the first connection (including repository initialization), bind the
approved account/target, role, deadline and all connections/retries/recovery,
and enforce the entire operation transport allowance. This seam does not
have a real adapter, provider meter, wire measurement, CAS store, protected
host authority, or enforceable billed-transfer ceiling. It makes no claim
that SQL result size, client received bytes, TLS/protocol overhead estimates,
or delayed project-level provider metrics are equal to account-wide billed
transfer. A lost/uncertain operation must remain conservatively reserved;
month boundaries, account/connection changes, and restore reconciliation are
external obligations. The established 1 GB pilot reserve and its check remain
unchanged. The prospective shared accounting ceiling is now 4,000,000,000
bytes (decimal), retaining 1,000,000,000 bytes of the 5 GB allowance. Existing
receipts that exceed this ceiling are held, and an oversized operation cannot
reach reservation authority. This is an admission threshold, not a provider
cutoff or proof of billed-transfer enforcement.

**Inline diagnostic:** the manually dispatched
`diagnose-neon-target.yml` contains inline Python and installs only psycopg,
not JobSift. In an explicitly guarded or malformed mode, it now fails closed
before dependency installation or the raw driver, without an adapter or
fallback. Default-off preserves its existing categorical diagnostic. The
workflow does not supply the guard flag from a trusted hosted configuration;
no configuration was added. It must remain held under the owner's existing
pause, and separately approved all-consumer admission wiring is required.
Source AST checks identify this explicit raw driver exception and every
currently known centralized Python call site; they are not a malicious-code
sandbox. Other unregulated consumers outside this repository (direct access,
old commits/retries, other projects, credentials or manual tools) are not
accounted for. Existing separate GitHub concurrency groups do not constitute
an account-wide atomic budget.

Verified locally with fake connector objects only. The tests exercise the
actual six entrypoints, default-off kwargs/transaction/close behavior,
guard-on absence, invalid flags, adapter denial/exception redaction,
no fallback, no retry and preservation of the existing read-only behavior.
No real connection, source request or production approval is implied.
