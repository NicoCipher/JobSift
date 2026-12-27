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

## Prospective injected Pegel fixture authority (not a live issuer)

The optional PegelFixtureSession connects the existing v1 SharedIndexQuota to the current fetch_pegel mock request. Its trusted test evidence binds literal source Pegel, a synthetic egress-scope digest (not an actual IP or account credential), immutable original scheduled slot/run, exact allowed market, initial ordinal and already reconciled synthetic Headcount floor. It precharges the requested maximum before the one exact mock GET; requires matching endpoint/query/method, HTTP 200 and complete partial JobList contract before settling actual raw count. Unknown reply, expiry, wrong response scope, impossible pagination or failed commit consumes the single observation opportunity, retains the charge and holds this session; another reply cannot replace it. An exact 429 also atomically extends the existing source-wide cooldown using the trusted fixture clock (never shortens a longer fence). A subsequent session checks the persisted fence both before and after reservation; already issued requests cannot be withdrawn. Confirmed version-one over-return is charged and halts the ledger even when pagination contradicts the returned count. No other source uses this session, and there is no production constructor, dispatch option or real transport.

The original run caps at most 40 attempts in one scheduled 30-minute slot, all sources combined, and the same slot has one immutable ledger scope. That provides a conservative local bound below Pegel's reported 60 requests/minute/IP, including concurrent duplicate attempts in this fixture. It does not prove actual keyless egress identity, other consumers' requests, distributed provider rate state, or valid present production floors. The egress digest is a trusted test assertion, not a persisted rate-limit owner. A real source issuer must independently establish those facts and enforce an atomic provider-specific egress window/cooldown in the shared ledger before any activation.

### Versioned quota evolution required for YubHub

The current v1 cursor JSON has an exact field set, dedicated Headcount and Pegel counters, and only those two source identifiers in attempt receipts. Do not alias YubHub to either existing bucket or add an allowlist label alone. A separately reviewed forward migration must:
- Pause all source activity and reconcile exact current totals, outstanding attempts, original run ownership, current provider-floor and restore continuity first. Preserve every v1 day/month/pending/confirmed/request counter, bootstrap owner, receipt token, original source and ordinal; unknown attempts remain charged.
- Introduce a new explicit version and dedicated YubHub counters and typed source-qualified rate/egress state without creating a new database or publisher. Migrate atomically once under the existing transaction lock; both old and new readers deny incompatible or partially migrated state. Do not infer a fresh ledger from missing/invalid rows or reset unknown usage.
- Charge all sources under the same immutable run/day/month policy; keep actual provider usage separate from conservative shared totals. Authenticate source-specific request and exact returned response before settling. Bind the actual free account or keyless shared egress and independent provider rate/floor evidence, not an invented account key.
- Prove v1-to-v2/repeat/concurrent migration, unknown pending carryover/rollback compatibility, exact source receipt validation, cap shares and durable provider-specific minute/rolling cooldown admission on disposable native PostgreSQL and SQLite before enabling any live path.

No migration or schema change is implemented here. JEH stays unresolved; Farro remains held.

### Pure v2 cursor-image preview (no storage operations)

The separate unconnected shared_quota_v2_preview module represents a possible candidate snapshot only. It requires an explicitly trusted test predecessor witness with complete authoritative snapshot, all source modes paused, prior/pending charges and egress holds reconciled, and an exact SHA256 over typed, uniquely keyed cursor images. The preview cannot obtain or attest these facts from production. It checks the original v1 aggregate schema and receipt shapes, pending attempt counts and maxima (including carried older days), globally unique retained receipt tokens, known current-period lower bounds, capped per-run precharge against the immutable record allowance, known overrun requiring halt, exact bootstrap owner/readiness, at most one retained initial bootstrap per UTC day (later analytics controls are not initial bootstraps), and no later visible current-day attempt until ready, quota run/marker timestamp bounds, and known source cooldown/feed cursor shape. A confirmed zero-maximum bootstrap overrun remains unready and halted; it is retained rather than misclassified as a missing receipt. Old-day late confirmation can increase the current aggregate request count independently of visible current-day attempts. Independent source cooldown timestamps may legitimately follow the quota aggregate. A partially pruned terminal history is not reconstructed from the aggregate or assumed absent; a past ready bootstrap owner may already be pruned according to v1 retention, while unresolved or current ownership must be present. External predecessor completeness is indispensable.

The in-memory successor changes only the aggregate raw JSON: version 2 plus dedicated zero YubHub confirmed/pending/request counters, reflecting that a valid v1 ledger cannot contain an accepted YubHub reservation. All other counter values, original run/ordinal/token/source/maximum/actual/bootstrap entries, timestamp fields and source-wide holds survive byte-for-byte. A typed source mapping differentiates YubHub from Pegel and Headcount; the proposed aggregate validator enforces the combined local caps without aliasing or resetting existing counts. No v2 run writer, source admission, rate issuer, live adapter, new namespace/table or account authority exists. No data writes or automatic migration on read occur.

The pure compare-and-swap preview recomputes both exact predecessor and candidate bytes and rejects stale or repeated application, changed successor, ambiguous pending identity, malformed fields, incompatible prior version and false witness flags. Existing v1 readers still reject version 2. Any actual migration would require a separately reviewed atomic compare-and-swap across the complete protected predecessor and an exclusive paused release/rollback protocol, native database tests, current quota and restore reconciliation, and a trusted keyless egress rate-state contract. A downgrade must never erase newly accepted v2 source receipts; until that design is approved, live operation remains off.

### Disposable v2 reserve/settle compatibility (no real migration)

A separate local-only FixtureSharedIndexQuotaV2 proves that the existing transaction, original ordinal, token, cap, unknown settlement, rollover and bootstrap receipt machinery can serve dedicated HCL/Pegel/YubHub counters without copying a ledger. The default SharedIndexQuota remains v1: it uses the identical two-source validation and counters, original cap rules and automatic v1 initialization only. No production caller is changed. A v1 reader rejects a v2 aggregate, and the fixture v2 writer refuses absent or incompatible state. The fixture writer requires a fresh separately seeded exact successor cursor image from the accepted pure preview (never upgrades the original v1 store), a typed synthetic source and egress digest, exact scope, original scheduled slot and trusted synthetic HCL floor. Remote stores are rejected. Reopening a modified seed without a separate re-attestation is denied. Neither the digest nor this class can issue real authority.

The existing shared transaction counts YubHub, Pegel and HCL separately; immutable pending maxima survive unknown outcomes, receipt mismatch/replay and confirmed over-return halt retain the previous safeguards. A conservative local slot maximum of 30 YubHub attempts and 60 Pegel attempts (subject to the lower 40 total run cap) is checked atomically within the shared writer; this is not proof of actual provider-wide rolling IP rates or other consumers. Existing per-source fixture cooldown is checked inside the same writer lock and preserved. No source request or transport is enabled by this compatibility test.

Real activation still requires an independently trusted complete predecessor and atomic paused migration/reconciliation protocol, protected source-qualified provider/egress identity and actual current floors/rate ownership, exact authorized source transport/response settlement and native PostgreSQL validation. Those requirements are not inferred from a synthetic seed. JEH resolution, actual application proof and delivery activation remain separate holds.

### Additional synthetic coverage

The local Pegel and YubHub fixtures exercise bounded index requests, exact
employer evidence, shared quota accounting and separate encrypted display
reports. YubHub schema-only coverage performs no employer requests. Unknown
or malformed responses retain pending quota; overreturns stop the fixture
ledger. Repeated observations are held, source identities remain distinct,
and source credit is preserved inside the private fixture report.

All observations and delivery rehearsals use synthetic data, disposable local
storage and mock responses. Existing default-off behavior is unchanged. This
coverage is not evidence of a live source, accepting application form,
production quota authority or delivery. Further live testing requires
separate trusted approval and independent source and verification evidence.

## YubHub & JEH shared admitted-core parity (fixture-only)

Headcount Labs, Pegel, YubHub, and JEH now share the same offline admitted-core
path (`persist_admitted_free_index_core_leads` + `DirectVerificationRunState` +
`approved_companies`), keeping separate source identities, attribution, and
default-off gating. Existing `job_scout/storage/shared_index_quota.py`,
`shared_quota_v2_preview.py`, ATS collectors, `daily_batches.py`, workflows, and
Farro (`#362`) are unchanged.

- **YubHub** (`job_scout/yubhub_admitted_fixture.py`): mirrors
  `pegel_admitted_fixture.py`, pairing `YubHubFixtureSession` and
  `FixtureSharedIndexQuotaV2` with `fetch_yubhub` and
  `persist_admitted_free_index_core_leads(..., expected_source="yubhub")`.
  Proves shared employer-GET dedupe across HCL/Pegel/YubHub, distinct
  `yub_*`/`pegel_*` counters, separate `Data by YubHub` attribution, 429/unknown
  retention with 0 employer GETs, and disposable batch replay.
- **YubHub + multi-market Pegel shared slot**
  (`job_scout/pegel_admitted_fixture.py`,
  `job_scout/yubhub_pegel_slot_runner.py`): extends Pegel's admitted fixture
  path to all four configured markets (`berlin`/`hamburg`/`munich` → `DE`,
  `paris` → `FR`, default `"berlin"`), and coordinates YubHub pages + Pegel
  markets in one slot sharing one `FixtureSharedIndexQuotaV2` ledger
  (sequential ordinals, distinct `hcl_*`/`yub_*`/`pegel_*` counters), one
  `DirectVerificationRunState`, and one decremented
  `remaining_employer_requests` ceiling. A YubHub 429/unknown holds only YubHub
  and lets Pegel proceed; a confirmed ledger-halting overrun stops both sources
  immediately; JEH stays explicitly `held_pending_shared_ledger_admission`.
- **JEH** (`job_scout/jeh_resolver.py`, `job_scout/jeh_mcp_transport.py`,
  `job_scout/jeh_admitted_fixture.py`): reuses `fetch_jobseveryhour` (persistent
  1-hour-per-feed fence in `source_discovery_cursors`), removes arbitrary
  `resolver_fn` callables, dict shortcuts, public live-mode bypasses, env-flag
  bypasses, and caller-supplied authorization objects.
  - **Fixture mode** (`run_jeh_mcp_session`): requires `_fixture_client`
    (`httpx.MockTransport` only, `follow_redirects=False`, `trust_env=False`).
    Sequence: `initialize` → `notifications/initialized` → `tools/list` →
    bounded `tools/call` `get_job` → conditional `DELETE` cleanup only if
    `initialize` issued a valid `Mcp-Session-Id`. Rejects `mode != "fixture"`
    and deduplicates duplicate `record_id`/slug entries within a session.
  - **Real MCP seam** (`execute_jeh_mcp_with_shared_admission`): **fails
    closed** (`status="shared_admission_unavailable"`, 0 requests sent) until a
    reviewed trusted shared admission and atomic quota reservation explicitly
    admits `"jobseveryhour"` (`_TRUSTED_SHARED_JEH_ADMISSION_TYPES` is empty
    today because v1 admits only `headcountlabs`/`pegel` and v2 preview admits
    only `headcountlabs`/`pegel`/`yubhub` while holding
    `free-index:jobseveryhour`).
  - **Session safety:** any mid-session `Mcp-Session-Id` change (stateless →
    stateful, stateful → different ID, duplicate/malformed header), cleanup
    `DELETE` failure (non-200/202/204, redirect, exception, changed header, or
    exhausted cleanup budget), or rate limit (HTTP 429 or 403+`Retry-After`)
    holds **every** candidate from the session with zero employer GETs and zero
    promotions. Wrong-listing, non-HTTPS, intermediary `jobseveryhour.com`,
    conflicting, prose-only, error, or non-structured responses stay held.
    Routes only via
    `persist_admitted_free_index_core_leads(..., expected_source="jobseveryhour")`
    with `authoritative_publication_date=False`.
- **JEH official MCP `get_job` contract** (metadata-only `initialize` +
  `tools/list` against `https://jobseveryhour.com/mcp`, zero job calls consumed;
  plus `Simba0315/jobseveryhour-mcp` `README.md`/`server.json`):
  - `Simba0315/jobseveryhour-mcp` (`com.jobseveryhour/jobs` v1.0.2) points to the
    hosted endpoint `https://jobseveryhour.com/mcp` and does not expose `get_job`
    in its local JSON-feed wrapper.
  - Hosted server: `name="jobs"`, `title="Jobs Every Hour"`, `version="1.1.0"`,
    stateless Streamable HTTP (`Mcp-Session-Id: None`), protocol `2025-03-26`, no
    API key.
  - Tool `get_job` (`readOnlyHint: true`, `destructiveHint: false`,
    `openWorldHint: true`): required input schema
    `{"type": "object", "properties": {"job": {"type": "string", "description": "The job's slug or its page address, as search_jobs gives them"}}, "required": ["job"]}`.
  - **`outputSchema` is not declared.** The exact JSON field name for the
    employer apply link and any MCP-specific rate-limit headers remain unproved
    until one approved `get_job` call.
- **Saved captures note:** no raw YubHub, Pegel, or JEH job-listing response
  captures are present inside this workspace VM; all parity tests above use
  isolated synthetic fixtures grounded in the audited OpenAPI/MCP contracts.

### Remaining operational gates

1. **Production quota v1-to-v2 migration & egress identity:** atomic paused
   migration with dedicated `yub_*` counters (plus a future `jeh_*` bucket if
   JEH leaves discovery-only hold), native PostgreSQL proof, and keyless shared
   egress rate ownership.
2. **Pegel network path:** prior `curl` attempt to `pegel.berlin` timed out
   (exit 28) through the HTTPS proxy with 0 confirmed HTTP responses.
3. **Production storage & pause:** Neon ≥1 GB reserve after the Jan 1 UTC reset,
   and explicit authorization before live sourcing or delivery.
4. **JEH shared admission & output schema:** real MCP requests fail closed in
   `execute_jeh_mcp_with_shared_admission` until reviewed trusted shared
   admission/atomic quota admits `"jobseveryhour"` and an approved bounded
   capture proves `get_job`'s output schema and rate limits.
5. **Farro:** remains held (`#362`); CC BY 4.0 covers `/v1/stats` only.

### Consolidated bounded live-test proposal (requires approval)

Disposable SQLite only, $0 spend, zero Neon/Sheets writes, no retries,
`follow_redirects=False` everywhere (**0 redirect requests followed**; any 3xx
consumes 1 attempt and stops that target). **Grand total ceiling: 17 HTTP
requests max** (16 if JEH remains stateless and sends no `Mcp-Session-Id`):

1. **YubHub (max 5 requests; 0 redirects, 0 cleanup):**
   - 1 `GET https://api.yubhub.co/search?q=software+engineer&country=US&arrangement=remote&page=1&perPage=12`
   - max 4 exact employer `GET`s
2. **Pegel (max 5 requests; 0 redirects, 0 cleanup; contingent on egress past exit-28 timeout):**
   - 1 `GET https://pegel.berlin/api/v1/jobs?market=berlin&role=software-engineering&postedWithin=7d&page=1&pageSize=12`
   - max 4 exact employer `GET`s
3. **JEH (max 7 requests; 0 redirects, 0–1 conditional cleanup):**
   - 1 `GET https://jobseveryhour.com/api/v1/remote.json` (1-hr feed limit)
   - 1 `POST https://jobseveryhour.com/mcp` (`initialize`)
   - 1 `POST https://jobseveryhour.com/mcp` (`notifications/initialized`)
   - 1 `POST https://jobseveryhour.com/mcp` (`tools/list`)
   - 1 `POST https://jobseveryhour.com/mcp` (`tools/call` `get_job` for 1 selected lead)
   - 0–1 `DELETE https://jobseveryhour.com/mcp` (session cleanup only if server returns a non-empty `Mcp-Session-Id`)
   - max 1 exact employer `GET` (only if `get_job` proves an explicit canonical employer URL matching the requested listing)


