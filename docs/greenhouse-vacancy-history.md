# Greenhouse vacancy history (draft)

A public posting ID is not necessarily a vacancy. Two entries share a vacancy
only with the identical official board, internal job ID and requisition ID.
A compact posting-to-vacancy ledger and the minimum verified first-publication
time survive retention. Conflicting exact identities abort the transaction.

## Explicit upgrade (not runtime or automatic activation)

The versioned upgrade entry point is
`python -m job_scout.storage.upgrade_greenhouse_vacancies --database-url ... --evidence ... --sha256 ...`.
It uses the existing global writer transaction lock and applies the additive
PostgreSQL bootstrap and evidence reconciliation atomically. Supply a separately
approved, SHA-256-pinned, first-party saved manifest including the board,
observation time, complete list of known IDs, verified internal/requisition
pairs and timezone-bearing original publication dates, and unresolved IDs.
Never manufacture identities from titles, link similarity, or first-seen time.
Review the input and the dry database replay before any real use. No
production connection from this PR is authorized.

Existing payloads receive metadata only, without changing observation,
verification or lifecycle timestamps. Group merges use the existing resolver
and preserve the export journal. The compact history also supports exact
historical/imported link identities even if old inventory payloads are gone.
Unresolved manifest IDs are held without adding fake mappings. Any unmapped
prior delivery on the board makes new aliases ambiguous. In the proposed
three-per-company mode, unproven board/vacancy coverage retains cap one;
the older default cap is not raised. The gate re-reads authoritative identity,
history and freshness immediately before a new append under the existing lock.
Already-confirmed after-images are reconciled without another append.

## Saved evidence replay

Exact previous main d8d5d9a old schema; saved Kalepa corpus 43 known posting
IDs, 19 resolved to 11 vacancies, 24 unmapped. The old delivery is seeded as
a disposable copy of the reported row 143. Two actual upgrade calls yielded
equal content/identity/journal states. 137 alternate blocked, 150 stale
before and after real pruning. Synthetic distinct fresh controls exercise
the actual batch selection, CSV finalizer and idempotent retry. They are
not new sourcing or delivery claims. Unresolved delivery and missing-pair
controls held. Separate evidence archive contains the exact local replay.

## Release boundaries

No profile, registry, scheduler, Gemini, production data or destination change.
#239 stays inactive. Require a reviewed migration manifest with verified
board coverage and bounded native query/transfer measurements before release;
no production transfer estimate follows from this disposable replay.
