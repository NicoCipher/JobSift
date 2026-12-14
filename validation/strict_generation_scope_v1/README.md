# Strict-generation scope verification

The same narrow read-only attribution is used by the disposable fixtures and
the default-off strict release gate. These validation entrypoints never
resolve a production connection, instantiate a repository, read Sheets,
prepare a batch, or commit a delivery. PostgreSQL fixture connections use
a timed repeatable-read read-only transaction and rollback. SQLite opens an
existing fixture in read-only mode.

The runtime gate is inert unless an exact strict binding is configured,
including client, registered destination, sourcing plan, authoritative
managed-or-file kind, revision and digest. Do not enable it until that binding
is independently confirmed. A held old generation is not discarded or
reprepared. Strict commit-only recovery is distinct from generic degraded
reconcile-only: it requires the existing generation, registered destination,
non-empty selection, and distinct owned-column journal before/after digests.
Only an exact owned-column after-image (including headers/row shape,
excluding client-controlled Status/unmapped values) can reconcile, and it
never allows another append. Failure never updates the batch's status.
For an otherwise current bound generation, an existing journal with only a
pre-image is uncertain, not evidence the request was unsent. Never append
again from that state; wait for the owned-column after-image. A genuinely
new generation with no journal can take its normal first attempt after
scope and freshness verification. A typed refusal inside that invocation's
last pre-send callback can restore only its own newly created, unchanged
journal under the exact generation lock; it does not resolve a preexisting
journal or one whose append was attempted. The bound store also rechecks
authority and absence of another pending generation immediately before
inserting a new prepared generation.

Normal release safety, Sheets dedupe, route caps, and unrelated profiles
are unchanged while the optional binding is absent. No workflow, deployed
brief, or live setting was edited. Run the disposable tests in
tests/test_strict_generation_scope_probe.py and
tests/test_delivery_profile_release_guards.py before attempting activation.
