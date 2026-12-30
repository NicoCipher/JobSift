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

The earlier unpublished pure vector donor
`5dfcf6184b427812ae1ed733c3d7dad28e44aae7` could not be recovered from
available local archives. It is not deployed and is retired for this
implementation, rather than introducing a second ledger. The shared pure
transition now lives with the existing transfer predicate:
`SharedTransferState` stores one month of opaque run digests and full debit
amounts. It uses monotonic provider/other-consumer floors and adds every
local debit; possible overlap with the meter is conservatively double
counted. A valid, fresh observation that exceeds the cap persists an
observation-only high-water checkpoint through the same CAS, with no
reservation or connection; a later lower observation cannot reopen that
committed floor. Invalid, stale or incomplete evidence cannot update it.
A competing CAS loser does not itself establish a durable observation;
the future protected issuer must independently establish current,
monotonic all-consumer evidence and continuity before any next claim.
There is deliberately no refund or automatic month rollover.
This can underuse the allowance but cannot erase an unresolved debit.
Independent, complete reconciliation remains required to reopen a new month.

`neon_transfer_journal.py` supplies an injected **fake-only** encrypted
aggregate adapter. An independent protected runtime must pin the exact
prior commit, parent and ciphertext digest and authenticate the account,
scope and continuity. The adapter creates one immutable child, attempts
one non-force expected-head CAS, and requires exact readback. Any denial,
lost acknowledgement, changed tip, rollback or uncertainty stops before
the schedule factory; a committed but unconfirmed debit remains charged.
Manual, automatic and maintenance claims share the same aggregate in tests,
but only the existing schedule callback is connected, and only to the
disposable injected interface. No actual GitHub journal, ref, protected
credentials, ACLs, anti-rollback authority, provider meter, trusted
settlement or controlled wire connector is supplied.

The prospective fixed Git-object transport in
`neon_github_journal_transport.py` implements only the exact repo, one
reserved journal-ref name and a single encrypted root blob. It validates
repository identity, exact ref/commit parent and tree/blob identities,
including locally computed Git blob and tree hashes. It creates one
child and performs one update with `force:false`, followed by exact
readback. All response bodies are capped and malformed/redirected/lost
results hold without retry. The existing GitHub REST contracts are
[references](https://docs.github.com/en/rest/git/refs),
[blobs](https://docs.github.com/en/rest/git/blobs),
[trees](https://docs.github.com/en/rest/git/trees), and
[commits](https://docs.github.com/en/rest/git/commits).
This proposed ref does not exist by virtue of this code; only synthetic
HTTP fixtures have executed it.

A future launcher must privately establish and independently verify
contents-write authority, the exact exclusive writer identity/token,
no force/delete/bypass or rollback continuity, the exact claim and
predecessor, and the bound direct TLS/no-retry HTTP transport before it
can supply the short-lived typed proof. GitHub credentials with
contents-write access are not inherently scoped to a single ref; actual
branch/repo rules and writer permissions must be inspected and approved.
The current code cannot establish any such proof or create a client,
credential, branch or workflow permission. No public journal should be
initialized, even encrypted, until its location and protection have
separate explicit approval.

No provider usage data, real credential, connection, workflow, scheduler,
state service, signature, hosted configuration or production change is made.
This code does **not** enforce account-wide billed transfer or certify
libpq transport bytes; a future approved operation adapter must independently
enforce the whole actual transport allowance, all-consumer continuity, exact
provider account meter and the existing stricter reserve. The 1 GB pilot
reserve and operational pause remain unchanged.
