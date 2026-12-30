# Shared index quota guard: isolated implementation, not enabled

This proof uses the existing source-discovery cursor table and its existing
authoritative transaction lock. No new table, credential, schedule, provider
request, new source, or live caller is enabled. The existing Headcount runtime
remains unchanged when the unconfigured guard is off. The ordinary cursor setter cannot overwrite this reserved
namespace. Native PostgreSQL CI is required before considering any integration.

## What is reserved, and what is measured

The current effective normal index limit is at most 60 records
(`min(60, max_health_checks // 4)`) and 40 requests per run. Existing internal
allowances are 90,000 records per UTC month (below the provider free allowance)
and 1,000 requests per UTC day. Lower explicitly authorized run caps remain
lower. The guard does not create a separate Pegel allowance; a possible
50-record/39-request Headcount allocation and 10-record/one-request Pegel
allocation would share the same ceiling. Only the two known source identifiers
are accepted by this isolated proof.

Each valid unique attempt reserves one request and its maximum possible return
before a GET may occur. One compact global aggregate row and one bounded
per-run row are updated atomically. No descriptions, source payloads, API keys,
or employer records are stored here. Every original ordinal and random receipt
token is immutable until its confirmed settlement. No duplicate/replayed
attempt, failed commit acknowledgement, stale run date, mismatched receipt,
unknown/malformed response, or exhausted limit returns new authority or refunds
a pending attempt. A process that dies leaves the charged maximum intact; no
lease expires or can be reassigned. Confirmed over-return is accounted as actual
when its period is trustworthy and freezes the proof namespace. An uncertain
period or amount is not reinterpreted as a successful refund.

Provider floors and local accounting are separate. In the absence of a trusted
account watermark proving inclusion of local charges, add the maximum observed
current provider floor to all independently charged local confirmed values and
outstanding reservations. This can conservatively double-count local usage; it
cannot undercount known overlapping/disjoint amounts by guessing inclusion.
Keep actual confirmed source counts separate from this conservative total.
Provider-account consumers not coordinated by this store, including the separate
isolated Headcount manual check and other API keys, remain outside local
authority between samples. Actual provider free allowance enforcement is still
independent.

## UTC boundaries and recovery

A trusted clock is read inside the existing discovery transaction lock. Reject
clock regression and expired original run date; if the commit acknowledgement
crosses a UTC day or regresses, return no permit and keep the charge. A future
transport must also enforce the exact original run/slot and admission deadline,
not merely create a new UUID or rewritable date to reuse an expired grant.

An unresolved possible record charge carries through every later UTC month.
An unresolved possible server-admitted request carries through every later UTC
day (already charged same-day requests are not double-counted). A same-month
late confirmed result settles the record maximum to actual; absent trustworthy
server admission day, conservatively charge its request in the response day too
without removing the old day charge. A cross-month nonzero pending maximum
does not settle merely because a late successful reply arrives: its provider
finalization period remains unproved. A confirmed zero-record control request
can settle its request conservatively in the current day. Cross-month over-return
holds the namespace instead of guessing a record period.

At most 1,000 unresolved attempts (including zero-record control requests) can
remain globally. Typed `last_denial` and compact read-only last-persisted
`diagnostics()` expose the reason and pending counters; no automatic reset or
expiry is safe. The diagnostics are never fresh admission authority. Old terminal
run rows are validated in a bounded batch and removed on rollover only when all
attempts are settled; unresolved rows remain, and past-date exact original IDs
cannot reserve. A malformed aggregate, inconsistent terminal row, or lost
acknowledgement fails closed. No source exposure or existing receipt semantics
are changed.

## Local resource measurement (synthetic, not Neon wire transfer)

Before the isolated caller/bootstrap follow-up, three ordinary maximum-size 40-request slots (each reserved up to 60 records,
51 confirmed in total) measured 240 quota transactions, 480 logical reads, 480
logical writes, and 763,959 serialized cursor-JSON bytes in total (378,099 read,
385,860 write; largest single row 2,488 bytes). This is about 23.7 MB of logical
JSON over 31 such days, not measured network transfer; SQL parameters, protocol,
transaction, and initial/rollover-only bookkeeping overhead are excluded.
Actual local requests 120, provider-reported 117, conservative requests 237;
actual local returned records 51, provider floor 45, conservative records 96.
No per-record query, full inventory or external calls. The existing Headcount
post-response usage/cursor writes are not removed by this isolated guard.

A single durable full-run grant could use fewer transactions (approximately
reserve+settle per run), but a lost worker retains all of its 60/40 maxima, and
a higher account floor observed during already-issued concurrent allocations
cannot be safely shared without further authority/transport checks. This proof
uses per-attempt precharge and explicit exact terminal entries. Old terminal
cleanup is bounded to 1,000 candidates per rollover and only reads compact
ledger records; unresolved count is bounded and never pruned.

## Release blockers

This is not a claim that normal or manual sourcing can be activated. Actual
runtime bootstrap must establish current trustworthy provider day/month floors,
without performing an unreserved usage request or treating missing/malformed
authority as zero. The existing provider-only monthly cursor and daily header
do not yet establish that shared bootstrap. Whole-namespace absence or a
pre-reservation database restore is indistinguishable from first bootstrap in
this proof: a future release must reconcile prior shared charges/outstanding
receipts under an approved restore guard, not initialize zero automatically.
Binding the original durable
normal/explicit run and UTC admission window, preventing replay after terminal
cleanup, and coordinating all active automatic paths must be proved before any
caller uses this API. The separate manually approved temporary no-Neon check
must not silently be routed through a new production storage path. Exact
external response charge/period/floor validation and pre-transport deadline
enforcement also remain caller responsibilities; their absence keeps this
isolated guard unactivated.

The existing HCL source license/receipt-provenance question and Pegel source
activation are separate. No real source call, inventory writes, delivery, or
changes to scheduler, production authority or cap configuration occurred.

## Isolated caller/bootstrap follow-up (not an activation)

The ordinary Headcount discovery entrypoint now accepts an explicitly injected
`SharedIndexSession`. No trusted production constructor exists. Its injected
`TrustedRunEvidence` contract must prove the same account, prior local-charge
reconciliation (including a restored or absent namespace), and immutable
original scheduled slot/run identity before any request. The initial bootstrap
may use an independently attested hard-provider-cap exception described below. The synthetic fixture exercises the existing analytics → count → list
entrypoint; it is not evidence of a live provider response or real authority.

The first zero-record usage analytics attempt of a UTC day acquires the one
compact `__bootstrap__` marker in the same transaction as its reserved request.
An uncertain commit/response keeps the marker and pending charge, preventing a
second bootstrap that day even under a different run identity. The exact
successful, authenticated current-day analytics receipt marks it ready; later
analytics keep their original count and are guarded normally. Old-day unknown
requests remain charged while a later UTC day may independently bootstrap.
A retry does not receive another permit for the same ordinal. The explicit isolated bootstrap exception permits one zero-record request
without a current provider floor only in the synthetic trusted context with
prior account/local-state reconciliation and independently attested provider
hard daily cap. External account headroom before that single GET is not
locally known. The pending marker prohibits data requests until authoritative
response proof arrives; no zero external-usage assumption. Neither an empty
prior state nor an unverified remaining header is authority. The exact
bootstrap bit is durable in the run attempt, and current-day marker ownership
is corroborated against that owner's actual pending/terminal-zero receipt.
Missing or contradictory marker alongside current-day local charges holds.

`JOBSIFT_SHARED_INDEX_GUARD` is deliberately unset/default-off. If requested,
ordinary and manual HCL callers lacking an injected session stop without a
provider GET. The current scoped publication workflow explicitly holds before
reading private policy or claiming its existing publication grant. It cannot
safely derive a scheduled slot from the current time: an immutable original
GitHub event/first-attempt/main/run-created-at proof is missing. A future
isolated permission decision would need narrowly scoped same-run metadata
(`actions:read`) only, with validated original scheduled identity; no workflow
permission or schedule is changed here. A delayed older first attempt is not
reassigned to a later slot. The isolated session additionally checks its
original slot's deterministic existing slot UUID, 30-minute ceiling and UTC
day before and after reservation. No GitHub workflow currently forwards the
Python guard flag; changing a repository variable alone would not activate it.

A trusted response adapter must verify exact account/current-day/month
coverage and debit from the exact GET. Current live response shape is not an
established complete authority contract: neither a `returned_records` total
nor a `Remaining` header alone proves a same-account daily cap floor. Missing
proof holds rather than making a second provider request. The test-only
injection supplies synthetic verified evidence; no source call is attempted.
The existing manually authorized, temporary no-Neon diagnostic remains
non-shared and is held when the shared guard is requested; no new store or
fallback is created. The injected session currently accepts only an exact HTTPX MockTransport
client with no auth hooks, proxy or env routing, and no redirects; it cannot
execute a live GET. A future authoritative adapter must prove transport
no-hidden-retry behavior and immutable event-to-scope binding. No free
source, settings, credentials, activation or publication are enabled by this
follow-up.

Additional steady-state work is one compact marker lookup and one exact
owner-run lookup (maximum 40 compact attempts) per guarded GET;
first daily successful bootstrap skips the absent owner lookup and adds one
marker lookup at settlement and two
marker writes total. It reuses the pre-existing analytics GET and the same
60-record/40-request cap, rather than adding a provider call or second quota.
Observed synthetic entrypoint: three GETs (analytics, count, list), one actual
record, zero pending on confirmation; the guard accounted all three requests.
The updated synthetic three-slot maximum-request replay (120 reservations +
120 settlements, 51 HCL actual records) measured 720 logical cursor reads,
482 writes, 694,373 read + 414,441 written JSON bytes = 1,108,814 bytes/day,
maximum individual cursor 2,730 bytes. An extrapolated 31 identical days is
34,373,234 logical JSON bytes (~34.4 MB decimal), not measured Neon network
transfer. Includes exact marker/owner corroboration and bootstrap-bit storage;
excludes first aggregate existence query, rollover/transaction protocol, and
legacy HCL usage writes. All 120 requests and 51 local records were retained;
provider floors of 120 and 51 conservatively yielded totals 240 and 102.
