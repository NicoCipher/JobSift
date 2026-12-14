# Exact-profile writer quarantine (disposable PostgreSQL proof)

This directory is not a migration or runtime entrypoint. Its SQL must only
be installed by the tests in a newly created local CI database. No deployed
schema, permissions, workflow, profile binding, Sheet, or provider is used.

The test marker is false by default on the already-existing profile row. To
model arming, the fixture takes the current prepare/finalize writer lock,
takes exclusive profile and registration row locks in READ COMMITTED, compares
exact profile and registration, then confirms zero unresolved prepared or
journaled generations for both registered destination identities, and updates
only the marker. It never rewrites a registration, plan, journal, or batch.

A guarded writer checks the narrow registered logical/legacy physical route
under a profile+registration row lock. Reuse the existing profile row as the
marker anchor: a transaction that read the false flag in an older PostgreSQL
snapshot must either see the updated flag or abort with a serialization
failure, not use an old marker. An old direct writer already holding the row lock
must finish before the marker reads pending; if its row lands, arming refuses.
The test covers committed and repeatable/
serializable old snapshots. Exact after-images are reconciled before arming
using existing recovery; an old failed, unjournaled retry must not start a
journal after the freeze. Related history and other client/destination pairs
are not frozen. An arming refusal does not delete the marker or any generation.

The specimen is only a quarantine. It freezes all new target prepares and batch-generation, status, error, journal, or
deletion changes, not just older runners. It cannot by itself open a new
review-only path, authorize a first run, distinguish actual fresh fan-in from
cache reuse, or fence a Sheet client that bypasses JobSift's journaling
entirely. Do not remove the marker as a shortcut. A real design must preserve
every existing approved writer/maintenance contract, prove migration and
database role boundaries, prevent changes to protected registration/control
while arming, and require exact fresh-inventory evidence separately before
exposing a reviewed release path. Do not ship or run this SQL.
