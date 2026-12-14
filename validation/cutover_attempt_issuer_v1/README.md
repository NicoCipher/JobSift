# Exact review-only issuer contract (synthetic)

The present JobSift owner-cookie gate authenticates access via a shared access
key and session signature. It does not yield a separately authenticated stable
approver subject and exact approval event. The GitHub dispatch path and
correlation IDs do not create those facts. The inventory workflow does not
configure a separate OIDC relying party or approved artifact validator.
GitHub [OpenID Connect reference](https://docs.github.com/en/actions/reference/security/oidc)
documents job claims including stable repository/owner IDs, audience,
subject, ref, workflow ref/SHA, run ID and attempt. A verified job identity
is not a human's approval, or a signature on report or artifact bytes.

This fixture never accepts a raw JWT or performs discovery/JWKS fetches. Its
workload-validator and independent owner-approval signing keys are ephemeral
synthetic test keys only. A real protected broker would validate the GitHub
JWT with an established OIDC library and pinned trust policy, enforce
immutable GitHub repo/run/attempt/ref/workflow identity and protected dispatch
authority (reject unpinned reusable workflows, or verify both caller and
executed-workflow ref/SHA), verify native artifacts and committed evidence using #174, then
attest the exact hashed artifact/reference receipt. A distinct owner verifier
must authenticate a stable authorized person in a distinct, fresh step-up
for this envelope and record the deliberate
**prepare one review** decision for the exact signed workload envelope,
client/destination, control epoch, registration and brief. Do not produce
both attestations from an owner cookie, GitHub job, or the same signing
principal. Preserve the offline native proof and scope gates from #174–176.

The synthetic verifier binds #174's CutoverRequest and ApprovedReference to
independent pinned workload/native proof and owner identity, verifies both
detached attestations, requires post-cutover chronology and short expiry,
and uses a short lock to reread exact checkpoint/quarantine/no-pending state
before remembering one exact authorization. Untrusted job actor names,
changed runs or attempts, repackaged approvals, drift and expiry cannot
authorize another review. The artifact identity is consumed separately.
Fixture consumption uses an in-memory mutex; it does not serve requests,
prepare jobs, or persist a grant. Real consumption must be the existing
#175–176 database writer transaction with the exact review row and expiry;
do not acknowledge an authorization independently of committing that row.
A lost or ambiguous production response must return only the exact existing
review or hold. No action here authorizes a first send.

Still required before any controlled implementation: approved private role
inventory and restriction of the shared workflow DSN, independent authentic
owner/actor/attempt broker, protected artifact/reference and issuer-key
lifecycle with revocation/drain, and bounded immutability/stale writer/rollback
proof on deployed-equivalent roles. Do not change an environment, workflow,
live database, authorization settings or dispatch from this fixture.
