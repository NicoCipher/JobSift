# Recover unused existing dual-region budget

## Actual configured ceilings

Normal automatic and normal manual discovery share the existing
`min(60, max_health_checks // 4)` Headcount record/direct-employer ceiling
and 40 index GETs/run. The existing three scheduled opportunities per
UTC day (00:43, 08:43, 16:43) imply at most 180 normal records and 120
index GETs/day, 5,580 records and 3,720 GETs in a 31-day month. This is
6.2% of the 90,000 protective monthly record cap (100,000 free external
allowance); the existing daily request cap is 1,000. These are arithmetic
ceilings, not observed usage, source availability, or delivery yield.
Manual additional runs are not counted here. Paired authorized scheduled
slots select exactly one region and already have their full existing
run allowance, not both halves. No additional slots, regions per slot,
cap, health/verification allowance, paid upgrade, or shared quota
authority changed. The standalone manual diagnostic remains separately
pinned; dual disposable diagnostic still caps records at 25 and employer
GETs at 15 (or lower requested bounds).

## Proven unused dual-region capacity

When both regions are configured, the first region reserves the peer's
initial share and the second receives any unused first share. Previously,
a completed empty peer could leave the first's exact next page unfetched,
even with enough records/request capacity left. This tranche allows
exactly one optional same-run reclaim list GET **only** when:

- First region processed positive records and committed its exact next
  cursor/page with no pending verification, stopped on its record share,
  and the peer subsequently completed successfully without provider or
  employer retry/stop.
- Existing remaining run and protective monthly allowance can fit the
  **entire unchanged pinned page limit**, existing index request cap
  permits the GET, daily exhaustion flag is absent, and the trusted clock
  is still on the same UTC day, both before re-entry and immediately
  after throttling, before any reservation or request accounting/send.
- The exact persisted continuation state (scope, projection, filters,
  original timestamps, page limit and cursor) still equals the first
  invocation's committed state when re-entered. If changed, hold with
  zero reclaim requests. No new count, query scope, page-size adjustment,
  cursor reset/expiry, pending-page replay, new country chunk, or second
  optional reclaim. Keep the normal next-region turn unchanged. A scoped
  one-region run never reclaims a peer's authority.

Use the existing request/accounting/verification handler for the one
continuation. Additional returned records and GET are **real debits**,
but deliberately within the already approved caps, not a duplicate,
retry, or extra source allowance. A provider floor increase, daily
limit, failed/partial peer, cursor change, pending verification, or a
pinned page that no longer fits leaves spare capacity unused. A legacy
small page can leave spare after this one cautious reclaim; it does not
justify further complexity, changing a cursor's page size, or a new
source/schedule.

The existing disposable dual-region Review route also had a separate
employer allocation gap: after both index searches completed, US got
half its employer cap even with a genuinely empty European index. It
still reserves the peer's half for any nonzero, partial, failed, skipped,
ambiguous or throttled peer. Only positive completed zero-record/zero-lead
peer evidence (with authorized countries and no failures/retry/stop)
allows the first region to use the already-shared remaining employer cap
**before** verification. No re-entry, repeat detail, duplicate form,
receipt mutation, relaxed filter or new cap. Normal one-region and manual
single-region diagnostic are unchanged.

## Evidence (synthetic only)

Exact old third-tranche baseline fails three positive controls: both
configured with empty peer and cap60 stopped after30; normal source
entrypoint under lower cap4 persisted2; disposable dual manual cap4
indexed2. New behavior:
- Same cap60 receives 60 distinct synthetic index rows, 5 index GETs
  instead of 4; only the extra exact continuation, no recounted query.
- Exact normal source entrypoint under cap4 receives4 distinct eligible
  postings, 4 employer GETs, 5 index GETs, 4 unique persisted jobs.
- Dual disposable Review under existing record4/employer8 caps gets4
  index records, 4 exact employer details and 4 visible application forms
  (8 distinct employer GETs), peer0; no actual submission/delivery.
- Peer1 leaves29 < pinned30, hold; near-month31 headroom uses30 via
  exact15+15, subsequent floor increase leaves insufficient capacity
  and no reclaim. Daily/run request cap, UTC day change (including
  during the final reclaim throttle), changed cursor,
  peer provider error or pending, first pending and scoped controls hold.
  Manual failed/partial/throttled/nonempty peer retains old half slice.

No real provider, employer, Neon, Sheets or paid service was contacted;
no activation, workflow, schedule or settings changed. Real daily yield
and actual source supply remain unproved. Max yield beyond the existing
60/40 slot and employer caps requires separate user-approved operational
capacity/cadence decision and authoritative shared-cap/continuity proof.
