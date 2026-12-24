# Client-owned Google Sheet destinations

JobSift treats a client's Google Sheet as a delivery surface, not as the system of
record.

## Ownership model

The client owns the workbook. JobSift owns:

- source/match evidence;
- dedupe and delivery history;
- campaign/batch state;
- logical destination identity;
- the mapping from JobSift fields to client columns.

Deleting or editing a delivered row in the client's Sheet does not make the job
eligible for redelivery. Duplicate protection is driven by JobSift's own ledger.

## Client onboarding

1. The client provides a Google Sheet URL and the worksheet/tab to use.
2. The client shares the workbook with the JobSift service account as Editor:

   `jobsift-sheets-publisher@jobsift-510120.iam.gserviceaccount.com`

3. The operator registers a stable JobSift destination ID and a column mapping.
4. During registration, JobSift creates the requested worksheet if it is missing. If that worksheet is empty, it writes the mapped headers into row 1 in separate columns. Existing non-empty worksheet contents are never overwritten.
5. JobSift reads the workbook metadata and header row.
6. Registration stores:
   - client ID;
   - logical destination ID;
   - spreadsheet ID;
   - Google's stable numeric `sheetId`;
   - expected tab name;
   - exact header fingerprint;
   - column mapping;
   - destination configuration fingerprint.
7. A prepared batch freezes the destination ID and configuration fingerprint.
8. Release re-verifies the current `sheetId`, tab name, and exact header before
   any append.

No test row is written during registration.

## Phone-friendly registration

This repository is public, so client Sheet URLs, spreadsheet IDs, client IDs and
column mappings must **not** be passed as `workflow_dispatch` inputs. GitHub
Actions run metadata is not a private onboarding store.

For phone-only onboarding, use the private repository secret
`JOBSIFT_CLIENT_SHEET_REGISTRATION_JSON`.

In **Settings -> Secrets and variables -> Actions -> Secrets**, set that secret to
one JSON object:

```json
{
  "client_id": "acme-client",
  "destination_id": "primary-jobs",
  "display_name": "ACME Jobs",
  "spreadsheet": "https://docs.google.com/spreadsheets/d/...",
  "tab": "Jobs",
  "column_mapping": {
    "Job Link": "URL",
    "Job Title": "Role",
    "Company Name": "Company",
    "Status": "Application Status"
  }
}
```

Then run **Actions -> Register Client Sheet -> Run workflow**. The workflow has no
client-data inputs. It writes the secret payload to a temporary runner file,
registers the destination, suppresses registration details from the logs, and
prints only a success message.

After a successful registration, delete or replace
`JOBSIFT_CLIENT_SHEET_REGISTRATION_JSON`. The persistent destination record is
already stored in Turso; the onboarding secret is not needed for delivery.

The client still shares the workbook with the service account as Editor:

`jobsift-sheets-publisher@jobsift-510120.iam.gserviceaccount.com`

For trusted local/admin environments, the same private payload can be used with:

```bash
job-scout destination register-google-sheet-file \
  --database jobs.sqlite3 \
  --registration-file /private/path/client-sheet.json
```


## Arbitrary client layouts

A client may have:

```text
Role | Company | URL | Recruiter | Notes | Application Status
```

JobSift can map:

```text
Job Title    -> Role
Company Name -> Company
Job Link     -> URL
Status       -> Application Status
```

`Recruiter` and `Notes` remain client-owned and are left blank on newly appended
rows unless the client fills them.

During uncertain-append recovery, edits to unmapped columns are ignored. A mapped
`Status` column is also intentionally mutable. Changes to headers, row structure,
JobSift-owned mapped values, the registered tab, or destination configuration fail
closed and require reconciliation.

## Physical worksheet ownership

A Google worksheet identified by `spreadsheet_id + sheetId` can belong to only
one JobSift destination. Registration fails if another client or another logical
destination already owns that physical worksheet.

This is a database-level invariant in addition to an application check. It
prevents a configuration mistake from routing two clients through the same
worksheet.

## Stable logical identity

Delivery history is keyed by a logical URI such as:

```text
client-sheet://primary-jobs
```

It is not keyed directly by `spreadsheet_id + tab name`.

This means a controlled destination re-registration can change physical Sheet
configuration without erasing prior delivery history for that client destination.

## Legacy migration

The existing global `JOBSIFT_SHEET_ID` / `JOBSIFT_SHEET_TAB` path remains
supported while current test/production destinations are migrated.

If a client has exactly one ready registered destination, the live runner resolves
it automatically from Turso. No global destination variable is required.

If a client has multiple ready destinations, JobSift refuses to guess. Set:

```text
JOBSIFT_DESTINATION_ID=<destination_id>
```

to select one explicitly.

The legacy `JOBSIFT_SHEET_ID` / `JOBSIFT_SHEET_TAB` pair remains only as a
fallback when that client has no registered destination. Physical Sheet
coordinates are no longer the authoritative delivery identity.

Validation-only runs remain isolated and never write to client Sheets.

## Failure behavior

Release is blocked if:

- the destination is missing or disabled;
- the registered Google `sheetId` disappears;
- the tab was renamed;
- the header row changed;
- a mapped target header is missing/ambiguous;
- the destination was reconfigured after batch preparation;
- the Sheet changed in a way that conflicts with the delivery journal;
- append outcome cannot be verified.

A failed release remains recoverable through the existing batch journal. JobSift
never silently changes the destination or column mapping to make a write succeed.

## Dormant Needs Review preview receipts

The explicit code-only `prepare_review_preview` / `finalize_review_preview`
entry points use the **same** registered client worksheet publisher, global
writer lock, and durable before/after append journal as ordinary delivery.
The preview purpose is separate; a receipt has no posting, match, ordinary
batch-item, verified-export or group-delivery foreign key, and contributes
nothing to verified quota or history. Its generation binds the public row,
purpose, parent registration and approval fingerprint. The immutable public
preview row contains only the direct employer link, title, company, and the
digest-covered label `Needs Review — Not Verified`. Private evidence and
missing-proof reasons stay on the encrypted Review path. An uncertain response
requires reconciliation; an unchanged read is not permission to append again.
A confirmed preview does not prevent later ordinary verified promotion. The
paired-region ordinary dedupe fence applies to that later verified receipt.
When a Review-provider posting with an explicitly dated publication older
than 72 hours and a paired confirmed match is deleted by inventory retention,
the existing minimal identity ledger preserves its exact provider/board/post
identity. UTC-day publication evidence must have its complete possible day
outside the 72-hour window; an ambiguous legacy civil-day boundary is
also held until its entire day is stale. Thus a shorter inventory-retention
window or a midnight representation alone cannot mark it known stale.
Its later uncertain discovery hint cannot revive it in either
Review tab. This does not retain undated, merely seen, rejected or unrelated
jobs, and does not prevent a separately verified fresh publication from the
ordinary delivery path. It cannot reconstruct identities already pruned
before this safeguard.

This is an **inactive code capability, not an enabled feature**. The existing
profile runner has an explicit preview-only invocation described below; no
scheduled workflow, deployed setting, configuration file or UI switch enables it.
Missing-proof allowances and provider opt-ins default to empty; each requested provider and exact allowed missing-proof combination
must be explicitly approved. Existing private evidence and the current brief
are checked again under the writer lock immediately before a possible append.
The initial preview receipt is scoped to one exact uncertain posting across
the paired US/Europe profiles; it does not invent freshness, form acceptance,
or practical-equivalence proof.

Activation prerequisites, **not performed by this change**:

* Review the exact optional missing-proof policy, any source licensing or
  required attribution, and the audience's permission to see the public
  preview. A hidden/protected tab is not a privacy boundary.
* Confirm both actual verified regional registrations, and approve a separate,
  initially empty tab in the corresponding workbook with the explicit Review
  Disposition header mapping. Register its actual numeric worksheet ID; a tab
  name alone cannot authorize publication or a legacy history import.
* Existing PostgreSQL installations require a separately reviewed schema
  installation using the purpose/preview-key additions in
  `job_scout/storage/postgres_review_preview_receipt_migration.sql`. No
  runtime initializer or scheduler applies this file. Older databases continue
  using their existing verified path; preview registration fails closed before
  a Sheet read when the exact schema is unavailable. Fresh disposable
  SQLite/PostgreSQL bootstrap includes the new columns; existing SQLite needs
  a separately reviewed migration or a new disposable database.
* Keep the preview and ordinary destinations separate. Direct verified history
  reconciliation refuses the preview URI and unpinned legacy physical URIs
  for its workbook. Historical import excludes labeled Needs Review tabs and
  exact unverified disposition rows; an exported workbook whose preview label
  and provenance were manually stripped is not verified evidence.
* Prove the hosted permissions, approved activation configuration and actual
  isolated provider evidence before allowing any preview publication. The
  local replay is synthetic; it does not prove a delivered real link, a real
  Europe destination, or an enabled automatic mode.


### Explicit preview-only invocation (currently unconfigured)

The existing `python -m job_scout.profile_delivery_runner` entrypoint does not
look at any private Review evidence by default. An isolated invocation requires
**all** of the following, and never runs the usual verified profile loop:

* `JOBSIFT_REVIEW_PREVIEW_MODE=true` and
  `JOBSIFT_REVIEW_PREVIEW_POLICY_FILE` pointing to an explicitly approved policy
  document, with the established `JOBSIFT_PROFILE_CONTROL_ID` exactly matching
  the active registered parent profile.
* The established protected `JOBSIFT_PROVISIONING_KEY` in the runtime; no key
  in a policy document or logs.
* A policy document with exactly these fields: `version`
  (`review-preview-v1`), `client_id`, `verified_destination_id`,
  `verified_config_sha256`, `preview_destination_id`,
  `preview_config_sha256`, and `allowlist`. The latter is a nonempty, sorted,
  duplicate-free array of provider + exact sorted missing-proof list pairs.
  No sample disposition is hereby approved. A policy omission, contradiction,
  or changed registration holds before Sheets access. Do not reuse a policy
  from another profile.
* No strict delivery binding, ranked manual run, or fan-in report in this
  invocation. The mode is independent of the ordinary profile's review/auto
  selection and does not change it.

Each invocation may reconcile **one** unresolved preview receipt, or publish
at most one newly eligible row. It checks the exact registered active parent,
existing encrypted records, policy, and numeric preview worksheet identity.
Pending recovery takes priority even after evidence expiry; an unchanged or
ambiguous read holds without a repeated append. It reports only the
content-free actions (empty, delivered, reconciled, held); held is a failing
exit. No source fetch, ordinary verification release, or verified history
import is performed by this mode.

This is a bounded invocation of the existing runner, not a new scheduler.
No checked-in activation policy or workflow calls it. The activation
prerequisites above still apply; the preview-only path may not be enabled
merely by enabling an ordinary profile or existing private Review feature.
