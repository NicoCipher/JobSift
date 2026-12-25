# Headcount hosted usage authority: isolated validation only

This adapter validates observed responses for the existing shared quota
session; it does not construct live transport, create credentials, change
permissions, read actual account state, or activate sourcing. The existing
session remains MockTransport-only and the current hosted workflow held.

Official contract reviewed 2026-12-25:
- https://headcountlabs.com/docs/rate-limits/
- https://headcountlabs.com/docs/errors/
- https://headcountlabs.com/docs/usage/
- https://headcountlabs.com/docs/openapi-reference/
- https://headcountlabs.com/docs/authentication/

The response must match the exact reserved authenticated GET object and
trusted one-request/no-retry send/receive observation, within the same UTC day
and immutable original slot. Key SHA-256 is compared in memory only, never
persisted/logged. It is not an account identifier. The existing shared
namespace is fixed across key changes. A protected owner/account attestation
must have independently verified account-wide free allowance, reconciled prior
and outstanding local charges and other sources, and reconciled backup/restore
state. No response or Python object establishes that protected trust itself.
An actual owner-attestation/restore adapter does not exist in this tranche.

Require complete single `X-Data-Requests-{Used,Limit,Remaining}` with exact
`-Window: day`, limit 1000 and consistent arithmetic, and complete single
`X-Data-Records-{Used,Limit,Remaining,Reset}` with limit 100000, consistent
arithmetic, and explicitly UTC next-month boundary. Undocumented reset
encodings are held; no epoch/unit guess. Duplicate, comma-joined, missing,
noncanonical numeric, stale Age or contradictory Date headers hold. Explicit
current UTC trusted send/receive interval is required even if Date is present.

Usage analytics must be the existing exact ungrouped, unfiltered UTC month
start→tomorrow GET, unique in-window day rows and finite nonnegative integer
counters. Only the existing reviewed synthetic `time_basis`/`group=all` shape
is accepted: unknown live schema is held, not guessed. Current query timestamp
must fall within trusted observation interval. Unexpected nonzero pending
requests are held rather than guessed to be covered by local maxima. Monthly
floor uses the greater of header used and the valid finalized record sum;
daily floor comes only from the day header (analytics omits usage reads).
A current-day charged-request count above the header is contradictory and
holds; prior-day or refused event counts never substitute for today’s floor.
This never subtracts reported usage or substitutes estimated request counts.

List requires an explicit valid charged header and takes the greater of that
count and complete returned rows. Analytics/count normally debit zero; a
missing Charged header on otherwise exact valid control response is accepted
as documented zero. Explicit valid nonzero control debit is surfaced to the
existing session as overrun, which halts the ledger and stops further GETs.
Malformed or contradictory accounting is held; uncertain reservations remain.
JSON parsing refuses duplicate keys and nonfinite constants, and is bounded
at 128 KiB analytics / 4 KiB count / 2 MiB list. These local parse bounds are
not measured transport bytes; future controlled transport must enforce receive
caps and prevent hidden retries/cache independently. No extra quota GET is
introduced; genuine network traffic remains zero.

Synthetic actual `HeadcountLabsDiscovery.discover` path, existing shared
reservation/session, and the strict validator now exercise analytics/count/list
and hold on missing daily floor and control overrun. These are mock response
examples, not a live provider certification. Do not enable any source, provider
credential, shared policy, workflow or production database until independent
hosted authority and native PostgreSQL proof are separately authorized.
