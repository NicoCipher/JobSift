# Isolated schedule CLI reservation bridge

This prospective code-only fixture reuses the previously reviewed
`neon_transfer_budget.py`, `neon_guarded_schedule.py` and their
contract tests (exact prior tree `59202fe890035db6b0f61c8d4446b62ca6e42b39`).
It connects the pre-existing whole-operation receipt admission to the existing
central Python Postgres connector for one actual top-level
`inventory_refresh.main` operation, `schedule-prepare`.

A privately injected synthetic launcher must provide independently trusted
expected operation scope, exact already-bound DSN/role, current clock, atomic
consume-once callback and a controlled connector factory. These are not
obtained from command-line arguments, environment credentials or trusted
GitHub metadata by the proposed code. The launcher is **not** constructed
by any hosted workflow; the guard remains off by default. When enabled
without a valid injected launcher (or in a malformed mode), the scheduled
Postgres CLI holds before creating a repository or calling the driver. Other
existing connector sites remain subject to their respective guarded holds.
The local SQLite path and legacy guard-off Postgres path retain their normal
behavior. A supplied launcher cannot be used for a different CLI operation.

The actual CLI verifies the already-known repository ID, expected operation,
selected backend, exact target and numeric scope arguments; the existing
preconnect validator independently checks receipt, period, account, stale
evidence, exact debit, claim time, deadline and predecessor. Only after one
consumed receipt may a controlled connection adapter be constructed. Its
scope covers the repository constructor, schedule store, recovery and due
decision. Before every guarded repository connection, check deadline and
monotonic time, exact site, DSN and the existing repository connection
arguments. No legacy driver is forwarded or selected by the guarded path.
An uncertain or failed operation is never refunded or retried by this bridge.
Scope is reset on success or failure. Existing SQL, transaction and output
logic is reused, including typed recovery blocking and the initialized-only
repository behavior.

The portable tests use fake connections for the actual repository constructor
and subsequent scheduler calls, not real PostgreSQL or provider requests.
A synthetic run consumed exactly one operation receipt and performed four
fake internal connections; duplicate, mismatched, expired, stale, malformed,
foreign operation/role/target or absent authority holds before an
unauthorized connection. Expiry after the first connection retains the full
reservation and blocks further connections. Tests retain the default-off
legacy connection and output contract.

The separate previously reviewed pure vector donor
`5dfcf6184b427812ae1ed733c3d7dad28e44aae7`
requires unmerged artifact lineage/staging/transport model dependencies.
They are intentionally not copied into this candidate. A disposable local
harness (outside this source tree) invokes that exact vector's
`propose_claim` against a fake single-process CAS and supplies the verified
shape receipt to the actual CLI, demonstrating one complete fake operation,
duplicate rejection and lost-ack retention. This harness is not a
standalone portable hosted CI test and does not establish signature,
protected predecessor discovery or durable CAS. Future dependency
separation and actual authenticated authority require separate review.

No provider usage data, real credential, connection, workflow, scheduler,
state service, signature, hosted configuration or production change is made.
This code does **not** enforce account-wide billed transfer or certify
libpq transport bytes; a future approved operation adapter must independently
enforce the whole actual transport allowance, all-consumer continuity, exact
provider account meter and the existing stricter reserve. The 1 GB pilot
reserve and operational pause remain unchanged.
