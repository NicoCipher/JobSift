# Exact optional Workable claim, disposable candidate

This is the Workable-only next step after #178. It runs only in the existing
loopback PostgreSQL test service with synthetic core and provider inputs. The
SQL is a fixture, not an installable production migration. The native
standalone Workable runner and scheduled workflow are unchanged.

## Authority, ownership and completion

The fixture owner verifies a real committed synthetic native shard fan-in
through #174's independently pinned reference and exact native receipt
contract. It approves one board, cohort, core run and artifact digest while
holding the existing writer lock. The scheduler watermark and completion
JSON cannot grant authority. The fixture conservatively requires positive
core membership so #174's candidate control can run; an empty but successful
core would need its own independently approved non-candidate proof.

The restricted NOLOGIN worker role cannot change the approval, attempt table
or native inventory. The local owner uses session authorization only inside
the test; this is a database permission rehearsal, not production login
verification. Row locks and uniqueness grant one token per approved cohort;
the token is returned only on the first claim. A contender or repeat receives
no token and cannot make a second request. The caller must see a successful
transaction exit before it even constructs the provider callback.

The shadow calls the actual Workable collector with the exact approved board
over a mock transport, capped at the current native budget of eight detail
reads. The completed observation passes through native
Workable fan-in with the attempt token in its plan identity. Completion
separately checks the durable successful run, observation, target and
membership, with a start at or after reservation and no unrelated target.
An uncertain claim, provider, persistence, or completion reply never frees the slot or
starts another provider. A known prior completion may be confirmed by exact
token/run without another collection. A complete empty optional observation
is still not a delivered or eligible job. Original age, location, direct
apply and publication eligibility are deliberately outside this candidate.

## Before any deployment

Replace the standalone caller only after an approved authenticated native
receipt issuer, one durable ledger, restricted persist/completion privileges,
and ambiguous-commit behavior have been reviewed for actual production
storage. Test a Workable-only default-off switch before a separate rollout.
Never add a second optional step, a fallback, or Breezy beside the existing
runner. No data changes, production access, provider calls, keys, scheduler
or publisher are included.


## Dormant exact-board entrypoint

The fixture now calls `collect_reserved_workable_canary` in the Workable
runner module instead of owning a second collector/fan-in implementation.
Only the injected claimant returns the exact committed cohort, board, token,
policy digest and reservation time. The entrypoint accepts no board, cohort,
environment switch or standalone fallback. It will not open a client or
repository when the claim is absent or invalid. The existing one-board,
eight-detail limit is unchanged, and confirmation checks a new native
successful receipt through the injected claimant. Neither a typed claim nor
a successful observation proves job eligibility or publication permission.

The CLI and workflow still call only the standalone entrypoint exactly as
before. The only reserved-mode caller in this change is the disposable
fixture. There is no runtime issuer or configured production claimant.
