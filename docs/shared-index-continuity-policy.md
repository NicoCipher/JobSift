# Protected shared-index continuity: isolated, default-off hold contract

The owner approved a procedural continuity rule: bind the existing free
Headcount account/key and original Neon production branch, pause all source
modes externally before any account/key/other-consumer change, connection or
database restore/import/rewind, then independently reconcile and re-attest
before restart. This is not an automatic rewind detector. A marker stored
inside the database can rewind with that database. A public or protected owner
assertion alone cannot prove account exclusivity or an unbroken ledger.

This code-only tranche defines a versioned wrapper using the **existing**
protected scoped publication policy bytes and pinned SHA-256. It does not
modify any configured policy, secret, repository setting, workflow, database,
connection, source schedule or account. No new storage or credentials. The
existing ordinary recurring v1/v2 policy formats and file-loader behavior are
unchanged; their parsers reject this new wrapper in the guard-off route.

## Contract (no live values in repo)

Outer exact fields: `version=publication-preparation-continuity-v1`,
`publication` (unchanged existing recurring v1/v2 policy), `continuity`.
Nested exact continuity fields:

- `version=shared-index-continuity-v1`, `mode=hold` (only permitted value),
  `namespace=shared-index-quota-v1`, canonical UUID4 owner continuity `epoch`.
- `valid_from`, `valid_until`: explicit canonical UTC seconds, max 31 days,
  within the inner recurring policy window. `account_evidence_at` binds
  independently observed existing free account and credential continuity,
  not a self-asserted account identity. No raw key, key fingerprint, account
  ID or DSN is stored by this contract.
- `database`: exact private `project_id`, `branch_id`, `root_created_at`,
  `last_reset_at` (explicit null or canonical UTC). A matching control-plane
  branch/reset value does **not** prove no logical restore/import.
- `pause_before`: exact triggers `account`, `key`, `other_consumer`,
  `database_restore`, `database_import`, `connection`; `all_source_modes_held`
  must be true as a policy condition, independently verified before use.
- `baseline`: `status=pending`, null `sha256` and `reconciled_at`; or an exact
  separately reconciled `status=reconciled` with nonzero SHA-256 of the compact
  baseline and canonical UTC reconciliation time. Pending can never match
  even an otherwise valid-looking evidence object.

Exact byte digest, duplicate/unknown field checks, bounds and times are
validated before any mock metadata GET. Independent proof is required of the
same protected policy digest/namespace/epoch, branch/reset and account evidence
observation, current compact baseline and time, all previous/outstanding and
other-source charges, existing account/key unchanged/paid usage off, all other
consumers reconciled, connection and restore/import unchanged, external source
modes paused, and protected Neon reserve ≥1 GB. Evidence must be current (same
UTC day baseline/account observation, within 30 minutes for independent
observation), and bind the exact immutable verified original slot. Unknown or
false condition holds. These are injected synthetic tests of a future trusted
adapter contract, not a way to construct actual authority from booleans.

The approved real compact baseline has **not** been inspected or changed. It
waits for verified ≥1 GB free Neon headroom and separate authorization. It must
reconcile exact existing shared namespace/marker/bounded unresolved receipts,
legacy HCL usage and other source charges without loading inventory. Any
account/key/other consumer, branch/reset, import/connection or owner epoch
change requires externally pausing before change, then new reconciliation and
policy epoch approval. If independent continuity cannot be established, remain
held; never initialize an absent namespace as proof of zero prior charge.

## Existing entrypoint behavior

The current `scoped_publication_workflow.run()` guard-on path still exits
before any provider GET, database/claim or ordinary source CLI. Without
injected mock metadata no protected policy is even consumed. With mock-only
metadata scope, read the existing pinned policy and validate the continuity
contract before a metadata request. Pending/mismatched/unverified facts hold
there. Matching synthetic proof allows only the pre-existing mock own-run
metadata validation; recheck evidence and compare original slot afterward.
Validate the inner recurring policy using its exact verified original slot,
then the same pure byte parser used by the ordinary file loader (no policy
file, DB connection, grant claim or source invocation). This proves only the
inner policy shape, not active profile/provider/board admission. The result is still
`shared quota account and transport authority unavailable`. There is no mode
that enables production, no constructed `ProtectedAccountAttestation` or live
session and no automatic restart. Actual hosted trusted metadata/account/
restore/transport adapters remain separate blockers.
