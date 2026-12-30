# Client delivery controls

JobSift separates **sourcing** from **client delivery**.

The shared inventory is refreshed automatically. A client delivery profile then
controls which registered Google Sheet receives matching jobs and how many may
be delivered during that client's local day.

## Delivery profile

Each profile is identified by:

- `client_id`
- `destination_id` — a previously registered client-owned Google Sheet
- `sourcing_plan_id` — binds the client SearchBrief
- `daily_quota` — maximum links for that destination per client-local day
- `status` — `active` or `paused`
- `delivery_mode` — `review` or `auto`
- `timezone` — IANA timezone used for daily quota accounting

The physical spreadsheet URL is never used as delivery identity. The stable
registered destination ID remains the duplicate-history boundary.

## Automatic sourcing

`Refresh Live Job Inventory` requests scheduled starts at minutes 17 and 47 UTC.
The durable scheduler selects an outstanding hourly cohort; trigger times are
not a guarantee that GitHub starts or completes a run.

Each run:

1. selects an oldest-due cohort from the production-approved ATS registry,
2. collects the cohort in parallel shards,
3. validates the complete shard artifact set before persistence,
4. persists the shared inventory to Postgres,
5. prunes full payloads beyond the 72-hour retention window,
6. reconciles every active client's existing Sheet links,
7. evaluates the retained shared inventory against each client's SearchBrief,
8. prepares or publishes only the remaining daily quota.

The cohort rotates automatically, so JobSift does not wait for an operator to
start sourcing before fresh jobs can exist.

Scheduled runs retain the six-cohort fast-provider coverage floor. The manual
`fast_provider_coverage_cohorts=5` canary raises the fairness allocation for
approved Greenhouse, Ashby, Lever and SmartRecruiters boards where it was limited
by the six-cohort floor. It does not change Workday settings, admission rules,
the yield bonus ceiling, validation, write serialization or the 50-link batch
limit. A manual refresh is live and can deliver to active destinations. Compare
canary and baseline with identical Workday and yield settings, and check actual
fresh eligible groups, runtime, provider errors and delivered rows before
considering scheduled promotion.

SearchBrief quality rules are not changed to satisfy quota. Posting freshness,
unknown-age rejection, matching, practical dedupe, historical suppression and
the per-employer cap remain authoritative.

## Scheduled HPE degradation

A scheduled refresh can advance with a **partial** receipt if the unchanged,
complete shard manifest validates, HPE alone reports a partial or rate-limited
result, and every other selected target succeeds. Missing, invalid or
misbound artifacts, other failed targets, and database errors still fail
closed. The partial receipt does not certify HPE. It preserves existing HPE
records and applies neither upserts nor invalidations from that board.
A later unrelated normal refresh cannot ship stored HPE rows while its latest
observed result is incomplete. HPE can resume after a successful observation.

For the next hour, the scheduled planner prefers other due Workday targets
where enough alternatives exist; it adds no provider calls or retries. Normal
hourly rotation then applies again. Manual inventory dispatch doesn't opt in
to degraded persistence or the scheduling cooldown.

During a degraded refresh the same serialized publisher uses only jobs
observed and persisted in that specific run. This scope expires one hour
after collection began and is checked again before a new append. Review-mode
profiles wait for a normal run; an existing unresolved batch can be
reconciled when its committed Sheet state is visible but won't be appended
from this path. A potentially dispatched degraded batch is never appended
again unless the original invocation is still making its first attempt.
A subsequent invocation may reconcile the verified after-state; otherwise
it stops for operator review. If the original worker observes expiry before
calling the publisher, it can clear the journal while holding the write lock
and let the next refresh prepare fresh work. A crash after the journal
commits can still leave a destination blocked rather than risk duplicate rows.

Inventory continuation is not proof of delivery. Check the fan-in report
for `hpe_deferred`, and separately check the client result for published rows,
an expired scope, quota, review, or a batch requiring reconciliation.

## Existing Sheet rows

Before preparing a client batch, JobSift reads the registered Sheet and records
every existing value in the mapped `Job Link` column as prior surfacing.

This prevents a manually added or previously delivered link from being
rediscovered and appended again. Existing links first observed during the
current client-local day also count toward that day's quota, without
double-counting links already present in the delivery journal.

If the Sheet ID, tab identity or registered header has drifted, delivery fails
closed.

## Recovery after a database rewind

A database restore is **not** an ordinary retry or a safe resumption decision.
Google Sheets are external to Postgres: a restore can move delivery history and
its journal backward while the visible Sheet still contains a successful append.
In particular, paired regional destinations cannot rely on the restored peer
history to prevent a duplicate when the backup predates the append journal.

For any separately authorized restore, apply these gates in order:

1. Quiesce both automatic and manual writers outside the database, including
   pending release attempts and any other writer to the registered tabs. Keep
   that hold throughout restoration. A restored profile may contain its old
   `active`/`auto` state, so verify both profiles are paused after restoration;
   do not rely solely on a previously saved pause flag.
2. Read and verify the full exact mapped Job Link column for **both** registered
   regional tabs and compare against independent last-known visible rows/append
   evidence. A wrong physical tab, wrong profile, header drift, inaccessible or
   partial read, missing expected row, unexplained change or competing writer is
   not proof of safety. Keep releases held in any of those cases.
3. In the restored database, with separate authorization, use the existing
   `ClientDeliveryProfileStore.reconcile_destination_sheet` for each verified
   registered profile to import observed visible URL history. This is prior
   surfacing evidence, **not** reconstruction of a delivery receipt or proof of
   which writer added the row. Repeat the reconciliation and verify no new
   observations for the same rows. Do not fabricate a lost or absent journal.
4. If the original delivery journal survived, a verified exact after-image may
   reconcile the known receipt without another append. A prior uncertain
   attempt or a before-image/absent journal requires a hold, not a new send.
   Revalidate both profiles' pending prepared generations against the reconciled
   history and current rules before a separately authorized resumption. Do not
   release a stale prepared batch or silently replace ambiguous history.

Disposable native PostgreSQL evidence on 23 Dec 2026: rewinding to before the
US journal, while a fake US Sheet retained an append with a lost response,
allowed a duplicate Europe append on the existing automatic path. With both
exact registered tabs reconciled first, the same rewind imported one visible US
URL, zero EU URLs and no invented receipt; repeat import added zero, the
prepared EU release was held, new EU selection was empty, and no new append
occurred. A later snapshot retaining the journal recovered the exact receipt
without another append. This validates a recovery procedure in a fixture only;
it is not an implemented automatic rewind detector or a production restore.

The current [Neon plan documentation](https://neon.com/docs/introduction/plans)
lists up to six hours and 1 GB of change history, one manual snapshot, and no
scheduled backup on Free. Actual project entitlement, RPO/RTO, protected storage,
restore permissions and resource impact remain separate verification requirements.
Never bypass the required free transfer reserve or enable a paid backup.

## Phone control

Because the repository is public, client IDs and Sheet destination IDs are
never accepted as public workflow inputs.

### One-time profile setup

Open **GitHub → Actions → Configure Client Delivery Profile → Run workflow**.

This one-time action reads the existing private
`JOBSIFT_CLIENT_SHEET_REGISTRATION_JSON` secret, registers or refreshes that
Sheet destination, creates the delivery profile, reconciles links already on
the Sheet, and returns an opaque 16-character `profile_id`. The public inputs
contain only non-sensitive settings such as quota, delivery mode and timezone.

### Routine controls

Open **GitHub → Actions → Client Delivery Control → Run workflow** and use the
opaque `profile_id`.

Available operations:

- **status** — reconcile the Sheet, then show quota, delivered today, remaining today, mode and state
- **list** — show the same safe status for all profiles, without client/Sheet IDs
- **pause** — stop new preparation/delivery
- **resume** — reactivate the profile
- **set-quota** — change the daily maximum
- **set-mode** — switch between review and auto delivery
- **set-timezone** — change the client-local quota timezone
- **run-now** — consume current shared inventory for that profile immediately
- **release-batch** — publish an explicitly reviewed prepared batch
- **discard-batch** — discard an unreleased prepared batch

The opaque profile ID is an operator handle, not a client identifier or secret.

### Review mode

`review` is the safe default. JobSift prepares a frozen batch and waits for an
explicit release. Jobs whose deterministic SearchBrief result is `needs_review`
remain eligible for this frozen review batch instead of being discarded. They
still require the operator's explicit release; review mode does not silently
upgrade uncertain evidence into a confirmed match. While a prepared batch is
unresolved, it will not prepare another batch for that destination.

### Auto mode

`auto` publishes a valid prepared batch automatically after reconciliation.
Only confirmed `strong_match` and `possible_match` decisions are selectable
in auto mode; `needs_review` remains excluded from automatic delivery. Use this
only after the client's SearchBrief and destination mapping are proven.

You cannot switch to auto while the destination has an unresolved batch prepared
in review mode. First release it after review or discard it if it is unpublished.
If a Sheet write may already have happened, reconcile it instead. The mode switch
will not publish or discard the pending batch for you.

## Quota behaviour

The quota is a daily ceiling, not "rows per run".

Example: a client target is 100/day and 14 links have already appeared on the
Sheet today. The next delivery request is capped at 86. If only 20 qualifying
fresh jobs exist, JobSift may deliver/prepare 20; later refreshes can continue
toward the remaining quota.

JobSift never pads a shortfall with stale, unknown-age, hybrid/on-site or
otherwise non-qualifying jobs.

## Onboarding another client

1. Create and verify the client's SearchBrief/sourcing plan.
2. Put that client's private registration JSON into
   `JOBSIFT_CLIENT_SHEET_REGISTRATION_JSON`.
3. Share the Sheet with the JobSift service account.
4. Run **Configure Client Delivery Profile** once; it registers the destination,
   reconciles existing links, and returns the opaque profile ID.
5. Use **Client Delivery Control** for quota, pause/resume, mode and run-now.
6. Leave the shared inventory refresher running.

A single client may have more than one registered destination. Each destination
gets its own delivery profile and quota.
