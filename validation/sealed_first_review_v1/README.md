# Sealed first review (disposable PostgreSQL only)

This composes the existing native fan-in candidate proof and strict frozen
scope proof with the existing writer-quarantine fixture. It is not a deployed
migration, operator endpoint, or permission to activate an alias. No production
DB, provider, Sheet, release, workflow, real identities, or data are involved.

The fixture's trusted owner pins the exact authorized attempt, reference,
request/report/artifact/run evidence, profile/control epoch, registration, and
full review request. The independent cutoff marker is persisted in the same
transaction as arming, before the synthetic native fan-in starts. Verify durable fan-in observations and membership,
unconsumed evidence, exact brief/scope and no logical or legacy pending work
under the existing writer lock and locked profile/registration rows. Require
local match evidence and unchanged candidate payloads. The proof has a trusted
fixture clock; request/evaluation age is not collection age.

The baseline quarantine hook returns false. The additional closed fixture
replaces only the INSERT hook. A private, exact-payload capability exists in
the same transaction and is bound to the backend and transaction ID. The
existing DailyBatchStore inserts and consumes it once; the enclosing
transaction commits the sealed generation and receipt together, or rolls back
both. No marker is removed, no journal or send becomes available, and the
prepared generation remains review-only. An identical acknowledgement-loss
retry can return the exact already prepared/still unjournaled generation;
changed scope, extra pending, wrong token or expired authorization holds.
There is no generic unfreeze, replacement, or conflict resolver.

Real wiring still needs an authorized migrator and separate least-privileged
runtime/authorization roles, a trusted immutable attempt-to-reference issuer
and independently pinned post-cutover cutoff, safe installation/rollback for
all old writer versions, durable provenance retention, and a reviewed private
caller controlling the entire shared writer transaction and constructing the
review request from the current validated policy and remaining quota. This test-only
authorization is seeded by a trusted fixture; it is not a service that
authenticates a GitHub actor or grants permission to send. Even a confirmed
first review is not a production release approval.
