# Profile plan cutover prerequisites

Disposable tests only; no production entrypoint, configuration, scheduler or
state migration. The test compare-and-set helper is not a production command.

- Prepare, finalize and profile-control mutations participate in the common
  writer transaction. The existing PostgreSQL translation of that transaction
  uses the same advisory writer lock. Checking exact profile state,
  registration and zero unresolved logical or legacy physical destination
  batches inside the lock correctly vetoes already-prepared or journaled
  state. An exact after-image may reconcile the old generation; history
  remains attached to the unchanged client/destination.
- A shared lock alone does not fence a stale runner queued behind the swap.
  The test holds an actual automatic runner after it reads its old profile,
  changes that profile to the alias in review mode under the lock, then
  releases the old runner. It still prepares a batch under the old scope.
  Its later plan check blocks dispatch, not preparation. Do not cut over
  while an old process can start or continue without the fence.
- Retained snapshots key on evaluation time. Reloading identical retained
  job data can change the scope without any successful inventory refresh.
  Do not use the evaluation timestamp, alias hash, or job first-seen clock as
  a post-cutover freshness proof.
- The ordinary resolver selects a managed brief by exact client/destination.
  A same-client sibling can keep using the unchanged file. The current
  managed schema permits one managed record per client; do not overwrite an
  unrelated existing managed record. Do not modify the shared file to obtain
  an exact-profile policy change.

A separately reviewed closed-by-default cutover needs an expected persisted
profile or generation fence checked under the shared writer lock by every
relevant prepare and release route, including a restart or stale process
without a process-local binding. Pin the reviewed target configuration and
status and retain all old journals. Link the first permitted preparation to
the durable identity of a successful, authoritative inventory fan-in after
cutover, with only review selected. A fresh draw from the cache is not a
substitute. Do not use the general profile setter, enable an alias, or append
from this rehearsal.
