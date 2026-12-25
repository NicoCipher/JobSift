# Isolated backend Sentry error monitoring (default off)

The optional Python backend monitoring dependency group (`service`) pins `sentry-sdk==3.1.0`,
verified against [official PyPI](https://pypi.org/project/sentry-sdk/3.1.0/).
The manual client uses the [official Python options](https://docs.sentry.io/platforms/python/configuration/options/)
rather than automatic FastAPI instrumentation. The existing trusted-development
loopback service is one boundary covered by this change. Its actual
unexpected exception still returns the same fixed `INTERNAL_ERROR` HTTP 500;
normal requests and handled errors (including 4xx, 429, and typed unavailable
responses) do not create monitoring events.

By default the reporter does not even import or construct the SDK. The ordinary
`SENTRY_DSN` environment variable is ignored. Before any future separately
approved monitored invocation, an operator would need to verify that the exact
public DSN belongs to the intended EU Sentry project, then supply the **private
execution environment** variables `JOBSIFT_SENTRY_ENABLED=true`,
`JOBSIFT_SENTRY_DSN` and `JOBSIFT_SENTRY_APPROVED_DSN_SHA256` (the lower-case
SHA-256 of that exact DSN). Only a canonical HTTPS EU ingest host/project is
accepted. Missing, invalid, altered or unapproved configuration stays off;
turning the switch off or changing the registered target also stops capture
from an already-created app. SDK envelope printing is refused. There is no
actual DSN or credential in code, docs, tests or this release, and no hosted
configuration is made here.

The service manually creates one isolated client for an unexpected error, with
no global `init`, automatic integrations, profiling, tracing, log/metric
capture, sessions, client reports, ambient proxy, or Spotlight sidecar.
Only a fixed error category and bounded checked-in service filenames/line numbers
are submitted; no raw exception, locals, source lines, paths, request, body,
headers, user, client/profile, posting, URLs, destination or provider content is
passed to the SDK. `before_send` reconstructs a minimal event by allowlist. The
network transport uses the official SDK custom Transport interface: one
process-wide daemon send slot, no queue, no retries, no redirects, validated TLS,
and a one-second configured HTTP timeout. The request never waits for egress.
Busy/cooldown events are dropped (at most one attempt per minute per process),
and an HTTP 429 or explicit Sentry rate-limit response disables further attempts
for that process. A stuck DNS/socket operation may outlast the configured timeout,
but occupies the sole slot rather than creating more threads. No event delivery
is guaranteed under overload or shutdown. Telemetry failure never replaces the
original HTTP result. A successful local
fake transport test is not proof of a successful real Sentry event.

## Actual runtime scope

The hosted Vercel operator currently uses `NEXT_PUBLIC_JOBSIFT_OPERATOR=1`
and `NEXT_PUBLIC_JOBSIFT_LIVE=0`, with same-origin server control routes and
GitHub Actions orchestration (see `frontend/README.md`). The Python factory
requires trusted development loopback in `ServiceConfig.check_development`,
and is not the current hosted operator backend. The `NEXT_PUBLIC_JOBSIFT_LIVE=1`
mode points to that separate local read-only service. The four Python module entrypoints `inventory_refresh`, `source_discovery`,
`live_runner`, and `profile_delivery_runner` also have default-disabled reporting
for an unexpected escaping programming error (exact built-in AssertionError,
AttributeError, NameError or UnboundLocalError). This is deliberately not a
report of every failed job: authorization/business/receipt/provider/DB/network
errors, ordinary parser/config failures and SystemExit/KeyboardInterrupt keep
their existing semantics without reporting. An unexpected exception is re-raised
unchanged after an optional, at-most 1.2-second join of only its own one-shot
worker. This allows fast telemetry to finish before CLI process exit while a
stalled send does not delay failure indefinitely or trigger a retry. The ASGI
boundary never waits. Only an allowlisted operation category and its checked-in
entrypoint's bounded relative stack lines are submitted.

The existing daily Database Maintenance workflow supports optional monitoring
only for its `Prune expired inventory` Python step. Its optional dependency is
pinned in the `monitoring` extra and installed only on the exact upstream
repository, main and first run attempt, with the owner-controlled repository
variable `JOBSIFT_SENTRY_MAINTENANCE_ENABLED=true`. An optional installation
failure leaves the retention command unmonitored; its existing command, schedule,
retention settings, failure status and subsequent expiry step are unchanged.
The reporting switch and separately verified DSN/digest are available only to
that prune step after successful optional installation; empty or invalid values
stay off. Repository secrets are not per-step access-control objects: their
references are narrowly scoped here, but trusted future workflow changes could
reference them. No secret or enabled setting is supplied by code.

Other worker workflows, including paused sourcing, inventory collection/fan-in,
manual delivery, matrix shards and the separate hosted operator, are not enabled
or covered by this workflow configuration. A bounded real event proof and
independently approved destination/credentials/activation remain separate gates.
No source dispatch, schedule, database, Sheet or frontend behavior is changed.
