# Free job index fixtures (P1 / JOB-5)

This candidate is **offline fixture-only**. No live index, employer transport, resolver, admission, inventory persistence or delivery is authorized by this module. Explicit boolean flags and the existing environment flags select fixtures, not production requests. Both index and employer clients must use trusted HTTPX MockTransport exclusively, with no ambient environment, auth, hooks, cookies, custom headers, client query parameters or mounts. Only the canonical pure coordinate parser is allowed; all resolver injection, arbitrary callbacks and remote stores are rejected. No workflow, registry, shared quota configuration, or existing runner is changed.

## Research and attribution (retained source claims; live use still requires approval)

| Source | Research terms and credit | Source rate limits / shape |
|---|---|---|
| YubHub | CC BY 4.0 structured fields only; Data by YubHub, https://yubhub.co | 30 requests/min/IP, ten-minute 429 cooldown, typed REST only; untyped public JSON feeds held |
| Jobs Every Hour | Personal and commercial with linkback https://jobseveryhour.com; link to job page if available | At most one request/hour/feed. Intermediary held; documented resolver response/rate contract not available |
| Pegel | CC0 1.0 structured facts only, not employer descriptions/logos; Source: Pegel, https://pegel.berlin and pegelUrl | 60 requests/min/IP, Retry-After, 404 unpublished markets skipped |

Farro remains held on unclear commercial license for /v1/jobs; JobYap unclear republication and N+1 details, Career Amplifier unclear terms and paid overage, Camide low quota/intermediary, Aramente stale in prior research. Other previously excluded indexes stay excluded. Retained terms claims are not newly verified here.

## Partial source contract proof

This follow-up uses the separately supplied source contract facts, not the complete saved vendor schema. Official reference pages: [YubHub REST](https://yubhub.co/developers/api-reference/), [YubHub data](https://yubhub.co/api/), [Pegel API](https://pegel.berlin/api). No data endpoints were accessed. Their full retained contract fixtures remain outstanding.

- YubHub: fixture GET only on typed REST `/search` or `/stats/by-facet/{type}/{value}`, reading `data.jobs`, `source_url` only and non-authoritative `enriched_at` epoch ms. A public feed or undocumented alternate URL receives no usable employer coordinate. No claim that the partial fictional row validates all sixteen vendor fields.
- Pegel: fixture JobList `data` list, typed version 1 and typed pagination, required ATS URL and exact per-job Pegel credit, active status and literal remote-only hint only. Unknown/ambiguous modes including remote and berlin-or-remote are held. Use the supplied documented role-family filter. The fictional positive is not proof of the full vendor enum or source response.
- Jobs Every Hour: feed intermediary only. No resolver path, including an injected guessed link map. Farro remains held.

## Safety and limits

- Normalize source-qualified record and exact employer coordinate separately, with region-specific matching. Same exact coordinate and identical employer label across regions can share one mock employer observation within an invocation, while each region keeps independent brief qualification. Conflicting index labels are held before observation rather than guessed. No authority to coalesce durable source attribution or delivery identity.
- Index metadata is not authoritative original publication. Reuse the existing four-provider exact detail seam and strict matcher. Only a synthetic strong match counts as `fixture_strong_match`: it is **not** an independently accepting employer application form, verified delivery, or actual job. Possible matches remain held. Actual profile/board authority is absent.
- Count all returned raw records, including malformed, filtered and over-requested records. A malformed URL or row-local normalization error cannot erase its already charged request/record totals or suppress other valid rows; retain only static hold/error categories. Stop normalizing at remaining local record budget, charge every returned row against the fixture allowance and do not send another index request when exhausted. A provider can return more than requested; this does not claim a network-side hard cap.
- A JEH fixture attempt requires a local SQLite store and atomic reservation in its existing cursor table before a mock send. Reservation remains after errors/timeouts, and an older response cannot replace a newer ETag. Missing/malformed/failed reservation holds. This is local test protection, not a production distributed rate/quota guarantee.
- The aggregate summary omits raw employer URLs/IDs and labels mode fixture_only, delivery_authorized false. Credits are retained in private normalized observations; no real downstream redistribution is authorized.
- The 1,200-row synthetic exercise spans 17 separate mock index requests (some synthetic over-return pages), 550 mock employer requests, and 212 fixture strong matches (YubHub 112, Pegel 100, JEH 0); these are not current shared production limits, live supply, billed Neon bytes or a forecast. No Sheet rows are created outside a disposable local test.

## Release blockers

A later, separately approved implementation must bind real source terms, exact transport and response caps, atomic shared quota/JEH feed reservation across processes, admitted exact boards and approved regional profile/brief, source-qualified durable cursor/resume, native publication/form proof for each ATS, commercial attribution retention, shared duplicate-safe delivery and privacy. Live operation remains off; no ad hoc resolver, extra database, publisher, or additional scheduler. Missing authority must hold before any source request.
