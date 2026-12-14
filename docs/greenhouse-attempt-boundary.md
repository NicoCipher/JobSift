# Dormant Greenhouse request boundary

Checked-in Greenhouse board API sends on the reviewed baseline:

| Path | HTTP egress |
| --- | --- |
| Scheduled/manual live source discovery and the ad-hoc discovery CLI | `SourceAdmissionProbe._request`, board list with `content=false` |
| Offline universe health validation, sample and full modes | `HealthProbe._request`, board list with `content=false` |
| Shared inventory collection and validation reusing its collector | `GreenhouseCollector._get`, board list with `content=true` and posting-details GETs |

Common Crawl discovers URL coordinates but sends its requests to Common Crawl,
not to Greenhouse. The source registry contains metadata only. Ownership and
replay validation use saved evidence, not Greenhouse transports. Publication,
application, external scripts/clients, and other processes are not enrolled
here.

## Dormant merge versus activation

The three checked-in API paths call one request boundary. With no gate installed
it immediately delegates to the old call with the same client, method, URL,
arguments, body and result/error handling. It does not parse the URL, examine
proof, or choose a transport in that branch. The gate starts unset in each
process. Only tests install it; native workflows can read a merged dormant
change without turning anything on.

In the configured fixture, a matching board or alias cannot fall through to
ordinary callers. Inventory, detail, alternate-region and noncanonical requests
for that board are held rather than borrowing its exact global health permit.
The installed scope is ambient only inside the process, including other
threads; a permit is local to its execution context. Do not bind it around an
ordinary loop or reuse an inherited child context as authority. The process
guard and context do not replace the durable single-use receipt.

The boundary trusts **injected** reviewed ownership/expiry (#172), a distinct
approved reservation (#169), and an independently durable claim adapter
(modeled in #177 and #180). None is configured by this code. A committed claim
is checked again against the clock just before its one protected send, with no
ordinary redirect, auth flow, retry or fallback. The injected transport must
itself be a trusted single-hop sender, without hidden HTTP retries or redirects.
A local denial is not a provider result and must not be used to invalidate a
board. An unknown or late claim burns the attempt; it never permits a retry.

Do not **install or activate** a scope with this change alone. All independent
scheduler/CLI processes and any other direct transport must first agree on the
scope and share the durable claim. The process context is not a cancellation
or revocation mechanism for in-flight requests; arbitrary caller-owned
clients and cross-host redirects outside the mapped paths are not governed
by this gate.

## Local holds are not provider results

A configured guard denies before normal HTTP on missing/wrong proof. If the
claim was burned, returned an uncertain receipt, or the single protected send
may have happened, report a separate burned/unknown hold; this does not
declare whether a provider received a request. Never retry or fall back
from either hold. A protected throttle or server error does not grant a
second send.

Native discovery continues other boards and flushes their genuine health
results. Its optional hold counters never count as provider-health checks
or observations. Alternate validation continues and checkpoints only completed
provider results; held targets remain pending. The shard artifact uses a
separate authenticated local-hold status, never provider success, empty,
partial, or failure data for that board. No held job, raw count, attempt,
observation, coverage, ranking input or invalidation is persisted. Completed
unrelated targets still go through ordinary fan-in, and any hold makes core
fan-in partial or failed. A held report blocks scheduled completion, stops
the native fan-in CLI after persisting genuine results, and blocks profile
delivery if that report is supplied directly. Existing HPE deferral and
no-hold reports keep their established rules; nonauthoritative partial
HPE alongside a local hold is not granted release or exception treatment.

The new hold marker only exists on configured paths. Older artifact readers
reject an unfamiliar hold status; plan producer/reader compatibility before
any activation. No database schema change is required for the hold because
it is not stored as a provider observation. The reviewed cohort stays
outside the selectable shared queue until owner authority, current
membership/aliases and all relevant egress are proven. Nothing here
authorizes a probe, increases a slot, certifies an adapter or establishes
live spare capacity.
