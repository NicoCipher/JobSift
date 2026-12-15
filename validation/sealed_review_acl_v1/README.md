# Cutover issuer and database role gate (disposable only)

## Repository boundary, not a production inspection

Inventory planning, fan-in and profile delivery, client delivery control,
review, provisioning, and diagnostics are configured from the same
`NEON_DATABASE_URL` GitHub secret/factory path. These workflow definitions do
not declare a separate database principal for an independent cutover issuer.
The source does not expose the live URL or actual database role privileges;
shared wiring is proved, live ownership is not. Do not infer a safe issuer from
a credential's name, an opaque profile ID, or a process environment flag.

The same-origin owner guard and profile-capability frontend dispatch existing
commands. Onboarding encrypts its request and verifies its ID/payload digest;
neither path attests that the exact current human approved a particular
post-cutover fan-in attempt, profile epoch, destination and hash. GitHub's
backup timer actor checks only authorize that timer route, not client cutover.
The read service's read-only transaction and application projection do not
create a separate database writer credential or issue approval.

## What this fixture proves and what it doesn't

Disposable PostgreSQL uses distinct newly authenticated non-owner logins,
scoped row grants, private ledgers, and exact request/handle/attempt checks
based on the real connection identity, not caller-provided actor headers.
The approved issuer can endorse only the pre-attested tuple. The blind
preparer can only ask if that exact tuple was endorsed. Ordinary workers,
readers and foreign scope cannot endorse, mint a permit, alter the marker,
cross the protected client boundary, or start a delivery journal. The test
runner's private owner fixture remains the privileged bridge: this is not a
deployed role mapping, broker, approval service, or proof all current writers
already use restricted logins.

The fixture reuses the native proof and sealed prepare. Bounded artifact
verification uses a read-only snapshot before the writer lock; the locked
step rechecks immutable identity, consumed state, the durable snapshot, epoch,
candidate payload/evidence and exact template before producing a one-time
review generation without changing the quarantine. No live work or send.

## Blockers before wiring

1. Inventory actual grants and owner membership privately; move the old
   application off any owner, role-administration or bypass privileges. Keep
   DDL/migrations separate; prove all legacy workflows and pooled connections
   use the restricted identity, revoke obsolete credentials and drain prior
   sessions. Read-only process settings alone do not constrain shared creds.
2. Build and independently review a trusted issuer using authenticated human
   approval and authenticated exact workflow attempt, stage, repository/ref,
   epoch, client/destination and report digest. GitHub dispatch success and
   operator UI capabilities do not create these facts. Store an immutable
   one-time delegation with expiry and audit; scope service grants narrowly.
3. Split ordinary writer, readonly and first-review operator paths. Replace the
   owner-held test broker with a bounded private security boundary whose
   caller cannot write permits, mutate registration/marker, export, or bypass
   the quarantine. Prove RLS visibility cannot hide a competing authority;
   use appropriately scoped internal conflict proof and no public ledger grants.
4. Prove privilege/lock ordering, cutoff/reference retention, startup schema
   checks and revocation before any migration or activation. First review
   confirmation never authorizes a send.
