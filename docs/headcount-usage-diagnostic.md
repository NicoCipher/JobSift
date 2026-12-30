# One isolated Headcount usage-response diagnostic — code only

The existing manually dispatched `Review source search` workflow has one
additional default-off checkbox, `headcountlabs_usage_diagnostic`. It excludes
all five existing network modes; the preflight refuses every conflicting
flag/scope/board URL and non-main/non-first-attempt/non-manual event before the
Headcount credential is supplied. No schedule, permissions, repository secret
or settings changes. Do not rerun a failed diagnostic; a later dispatch needs
separate approval because this code-only change does not authorize a GET.

The diagnostic is deliberately not hosted production/account authority. It
performs only the existing documented authenticated zero-record analytics
endpoint, `GET https://api.headcountlabs.com/v1/usage/analytics`, with exactly
`from` (UTC month start) and `to` (UTC tomorrow start). No provider API request
for jobs/count/list, employer verification, GitHub metadata, Neon, Sheets,
registration, delivery or journal. No local or remote job storage.

The exact hosted main workflow/repository name and ID, first attempt, matching
workflow SHA, explicit mode, no proxy or database/Sheets credential environment
must be present before direct transport. These are local diagnostic gates,
not verified original scheduled-run/account authority. The only credential is
the already-existing Headcount key supplied to this one step. No new key,
permission or account changes. No raw headers, body, token, fingerprint, job,
quota count, account ID, request ID, query time or response error are output.

Transport: HTTPS certificate verification, HTTP/1, zero automatic retries,
no redirects, no proxy or client-auth retry hooks, explicit no-cache/no-store,
identity encoding only, one unambiguous JSON media type, 128 KiB bounded
analytics body, short 2s network operation timeouts and a 10s monotonic
acceptance deadline; shell hard timeout 20s (DNS/OS can outlast a per-operation
read timeout). Declared oversize refuses before read; unknown length streamed
in bounded chunks and stops immediately after first overflowing chunk. No
retry even on ambiguous provider receipt. Observe UTC send/receive same-day,
nonregression, optional Date and Age freshness checks. No real GET has been
performed by this implementation/test work.

Output is fixed enum-only JSON in the workflow step summary: `result`,
`request`, `transport`, `daily_quota`, `monthly_quota`, `analytics_period`,
`control_charge`. Missing/invalid/contradictory proof holds; transport failure
never prints raw provider exception. A unique syntactically valid positive
Charged header is reported categorically as observed overrun, not trusted
ledger settlement. Missing charge is documented zero only after complete safe
analytics and day/month shape proof. Success is `verified_response_shape`,
not account authorization or permission to activate. No `ProtectedAccountAttestation`,
`Reservation`, `ResponseObservation`, `ProviderFloor`, settlement or durable
quota state is constructed by this path.

The existing strict response authority parser's pure usage fields were
extracted unchanged and reused here (with shared tests for exact cap/window
parity). Official field references and the synthetic accepted `time_basis`
subset remain documented in `docs/headcount-usage-authority.md`. Actual hosted
response shape, same-account owner/restore reconciliation, original scheduled
authority and native database gates remain unresolved. Even a successful
response-shape diagnostic is only evidence for the later validator/authority
work; no source can be activated on that basis alone.
