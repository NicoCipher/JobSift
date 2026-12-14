# Shared optional ATS slot rehearsal

This dormant coordinator has no call site in a workflow, provider runner or
runtime configuration. It owns no database schema, API client, switch, delivery
destination or publication policy. The default branch delegates unchanged to the
existing standalone Workable behavior. Shared mode has no fallback to standalone
Workable: either one atomically reserved approved board is dispatched, or no
optional provider is contacted.

A future adapter must reserve against the existing #142 reservation design,
using the trusted successful native fan-in and exact logical cohort, then
commit ownership before starting any request. It must complete only after
independent proof of a successful committed inventory run for that reserved
cohort, provider, and board. A partial response, uncommitted or wrong-source
result, or ambiguous retry cannot free the slot or repeat the request. The
mock tests prove dispatch and routing contracts, not deployment.

The PostgreSQL candidate remains separate in #142. Do not install it or enable
Breezy because this rehearsal passes. In a disposable test of that candidate
against current core fan-in, the losing reservation correctly declined and
wrong-provider completion refused. The existing standalone native Workable
runner still independently made a request while Breezy held the reserved slot.
Any approved rollout must replace that invocation as a single mutually
exclusive switch, not add a second optional step. Verify the exact allowlist,
host credentials, production storage/retention and delivery policy separately.


## Refresh on current main

Rehearsed against main `b10a115337b8d983392aedf4573399b3bcb88e73`. No workflow,
runtime caller, database SQL/schema, collection, or publication behavior is
changed: the PR contains only this document, the pure offline coordinator,
and its tests.

The new disposable test uses the existing fake-provider shard fixtures with
the real native fan-in persistence and scheduling-completion code. A partial
core leaves its cohort due and starts no callback; a newly committed,
healthy core can run only its reserved synthetic Workable or Breezy
callback, and a repeated completion receipt cannot start a second one.
Separate tests simulate lost collector and completion replies, neither
of which returns the slot or calls a different provider. A static
workflow check verifies the single standalone Workable invocation stays
after native fan-in and cohort marking and before profile delivery.

The optional ledger is a synthetic in-process double in these refreshed
tests. This is not proof that production reserves one shared slot, that
the old #142 storage is installed or current, or that Breezy is live.
No ATS endpoint, Sheet, production database, or workflow dispatch was
called. The earlier disposable PostgreSQL result above is historical;
the current-main port does not include or execute #142's SQL.
