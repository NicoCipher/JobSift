# JobSift inventory backup trigger (disabled by default)

This change only prepares a second way to ask the existing inventory workflow
to run. It does not configure a timer or change native GitHub cron, grants,
collection limits, completeness checks, delivery journal, or sheet destination.

A proposed timer may request UTC slots ending in :25 or :55. The same logical
hourly cohort and writer queue as native runs determine eligible work. A backup
is ignored unless explicitly enabled, started before its 20-minute window closes,
on the default branch and in the first run attempt, from the dedicated approved
identity. Normal manual and scheduled runs do not require backup variables.

Do not configure variables or deploy a timer as part of this PR. Before a
separate rollout, verify the timer's attributable identity using a disposable
target, ensure it declines when a matching native run is already in flight, and
use one durable dispatch intent per workflow and slot. The timer supplies a
new opaque 32-character lowercase hex reservation ID in `timer_request_id`.
The slot and this non-secret ID appear together in the backup run title. A
lost/ambiguous dispatch response is reconciled read-only by matching that exact
title plus repository, workflow, trusted numeric actor, default branch, head,
event, attempt, and creation window. An absent or ambiguous match is never a
retry signal. A matching run is a dispatch receipt, not proof of a completed
cohort or a Sheet delivery. Do not put credentials or custom data in the ID. Record native runs,
timer runs, and ambiguous outcomes separately.

Acceptance after approval: prove one automatic delivery to the existing
JobSift client Sheet and a later automatic healthy run without duplicates.
Stopping the external timer and clearing the enable variable prevents new
backup starts; it does not stop a run that already passed the guard.


### If main moves during dispatch

Pass the SHA recorded in the durable reservation as `timer_expected_head_sha`.
The admission guard checks it against the event SHA before setup or scheduling.
If the exact actor, slot and token are seen on a newer commit, readback reports
`head_changed` and keeps the reservation unresolved. Do not re-dispatch the slot.
If the API returns a run ID, require it to match the authenticated run readback;
a returned ID is not evidence that an inventory run or a delivery completed.
The native schedule and normal operator dispatch paths do not rely on this
backup-only marker. Keep the backup disabled pending separate approval.

Before even reserving an optional fallback, the read-only preflight requires a
fresh complete authenticated view of all active inventory runs and recent
terminal runs. It holds for any queued/running inventory event regardless of
ref, an unresolved earlier dispatch, recent non-success, or head drift. A
recent successful native or ordinary manual run covers the hour. A readback
cannot make the dispatch race-free: keep the existing shared queue with
cancellation off and require an atomic durable slot reservation. Nothing in
this proof activates a backup or changes the native schedule.

The staged local SQLite reservation admits one caller per slot and one pending
slot per durable file, including across process restarts. A matched but queued
run or GitHub success alone does not release the hold. Duplicate run IDs in
the readback leave the reservation unresolved, even if only one title matches.
Closure also requires the schedule-complete.json from the authenticated
jobsift-refresh-result artifact for that exact GitHub run and head SHA. It
must prove the cohort was newly marked complete after healthy fan-in or the
explicitly approved, committed HPE deferral. This does not prove delivery.
The staged code does not fetch or authenticate that artifact itself. Do not
mount separate copies, or use this as cross-host coordination; actual
credentials/storage, race replay and production activation are separate approvals.
