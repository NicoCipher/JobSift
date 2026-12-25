# Free Job Indexes (P1 / JOB-5) — Audit, Design & Synthetic Scale Benchmark

## Scope & Coordination Boundaries
- **Branch:** `feat/free-job-indexes-yubhub-jeh-pegel` (from `origin/main` `d65e468`).
- **Zero overlap with Cipher's active work:** adds only `job_scout/free_job_indexes.py`, `tests/test_free_job_indexes.py`, and this doc. Does **not** modify existing ATS collectors/contracts, `job_scout/headcountlabs.py` (PR #359), delivery code, privacy/redaction modules, workflows, schedulers, or `frontend/`.
- **Default-off & no live runs:** all adapters require both `JOBSIFT_FREE_INDEXES_ENABLED=true` and their per-source flag (`JOBSIFT_FREE_INDEX_YUBHUB_ENABLED`, `JOBSIFT_FREE_INDEX_JEH_ENABLED`, `JOBSIFT_FREE_INDEX_PEGEL_ENABLED`). No production sourcing, Neon/Sheets writes, paid APIs, or scheduler changes.

## Researched Free Source Audit Matrix (2026-12-25)

| Source | Auth / Cost | Terms & Commercial Reuse | Attribution Required | Rate Limit / Caching | Official Employer Link | Disposition |
|---|---|---|---|---|---|---|
| **YubHub** (`api.yubhub.co`, `feeds.yubhub.co`) | Keyless, £0 | **CC BY 4.0** — explicit commercial reuse & redistribution permitted for structured fields (not employer original ad text). | `"Data by YubHub"` + `https://yubhub.co` | 30 req/min/IP on `/search`; 10-min 429 cooldown; hourly feed cache (facet JSON up to 100 jobs/req) | Yes (`source_url` / `apply_url`) | **Integrated (Tier 1, default-off)** |
| **Jobs Every Hour** (`jobseveryhour.com/api/v1`) | Keyless, $0 | Explicit permission for **personal & commercial projects** with linkback and ≤ 1 fetch/hour/feed. | Link back to job page or `https://jobseveryhour.com` | **≤ 1 req/hour/feed** (enforced persistently in `source_discovery_cursors`) | Intermediary URL in JSON feed; official apply link via MCP `get_job` resolver hook | **Integrated (Tier 1, default-off; held as `needs_employer_url_resolution` without resolver)** |
| **Pegel Jobs** (`pegel.berlin/api/v1`) | Keyless, €0 | **CC0 1.0** structured facts (excludes employer descriptions/logos; already in `shared_index_quota.py:_SOURCES`). | `"Source: Pegel"` + `pegelUrl` | 60 req/min/IP; honors `Retry-After` on 429; skips HTTP 404 unpublished markets | Yes (`atsUrl`) | **Integrated (Tier 1, default-off)** |
| **Farro** (`api.farro.im/v1`) | Keyless, $0 | OpenAPI 3.1, zero-log privacy, `ETag`/`304`, `earlier_listings` repost history; **no explicit commercial license stated for `/v1/jobs`** (CC BY 4.0 covers `/v1/stats` only). | Credit Farro | 100 req/min/IP; `Retry-After: 60`; `ETag`/`304` | Yes (`apply_url` + `source`) | **Isolated Draft PR (`feat/free-index-farro-terms-gated`), blocked pending terms clearance** |
| **JobYap** (`jobyap.com/api/v1`) | Keyless, $0 | ToS covers accounts/comments; no explicit commercial API redistribution license; asks to avoid bulk requests. | Link back | Cache headers; page size ≤ 50 | Only via `/jobs/{id}` (N+1) | Deferred (unclear commercial API terms) |
| **Aramente EU Tech Jobs** | GitHub | MIT/CC BY | CC BY | Repo `pushed_at` `2026-11-17` (>30 days stale) | Mixed | Excluded (stale >72h) |
| **Career Amplifier** | API key required | `/api-terms` returned 404; commercial wording ambiguous; paid overage tier | Yes + notification | 5k credits/mo | Unknown | Excluded (key + ambiguous terms) |
| **Camide** | API key required | Commercial allowed; 1,000 jobs/mo hard stop | Unknown | 30 req/min | LinkedIn/Indeed/SEEK focus | Deferred (key + low cap) |
| **Jobicy / Himalayas / Remotive / WWR / Adzuna / Arbeitnow** | Mixed | Previously screened out in `JOB-25` / PR #261 (downstream rights, paid direct links, or noncommercial terms) | — | — | — | Excluded |

## Shared Pipeline Reuse & Guardrails
- **Exact official verification:** routes `greenhouse`, `lever`, `smartrecruiters`, and `workday` coordinates through `job_scout.exact_core_posting.observe_exact_core_posting` with separate non-authoritative `DiscoveryOrigin`. Index dates (`enriched_at`, `posted`, `posted_at`, `firstSeenAt`) are never treated as proof of employer publication age.
- **No new database or tables:** persists `429 Retry-After` cooldowns, Jobs Every Hour's 1-hour-per-feed fence, and `ETag` conditional cache headers in the existing `source_discovery_cursors` table via `SourceDiscoveryStore` under `free-index:<source>`.
- **Shared caps & fault isolation:** defaults to `MAX_RUN_REQUESTS` (40) and `MAX_RUN_RECORDS` (60) from `job_scout.storage.shared_index_quota`. A failing, 404, 429, or malformed source never blocks the others.
- **Privacy:** `FreeIndexRunReport.public_summary()` outputs only allowlisted aggregate counts, ratios, and attribution notices — zero raw URLs, posting IDs, or private employer coordinates.
- **Delivery safety:** verified jobs flow through `evaluate_recent_inventory` → `prepare_daily_batch` → `finalize_daily_batch` with unchanged 72h freshness, open-role, US/EU region, remote, management-avoidance, and dedupe checks.

## Synthetic Scale Benchmark (`tests/test_free_job_indexes.py`)
1,200 synthetic indexed postings across 17 bounded index requests (YubHub: 6×100, Pegel: 4×100, Jobs Every Hour: 7×≤30) spanning US and Europe with overlapping duplicates (60 cross-source + 80 prior-seen), stale/unknown/closed/manager/Ashby/non-software rejections:

| Source | Raw Rows | Index Reqs | Employer Reqs | Verified Eligible | Yield / Index Req | Yield / Total Req |
|---|---:|---:|---:|---:|---:|---:|
| **YubHub** | 600 | 6 | 420 | 140 | **23.3333** | 0.3286 |
| **Pegel** | 400 | 4 | 160 | 100 | **25.0000** | **0.6098** |
| **Jobs Every Hour** | 200 | 7 | 80 | 40 | 5.7143 | 0.4598 |
| **Combined** | **1,200** | **17** | **660** | **280** | **16.4706** | **0.4136** |

- Transfer bytes: **295,612 B** index + **156,072 B** employer = **451,684 B** across 677 total requests (~667 B/req).
- **Important:** these are synthetic mock benchmark measurements demonstrating pipeline throughput, deduplication, and request efficiency — **not** live production yield or Neon wire transfer.

## Release Prerequisites Before Activation
1. Confirm Neon ≥1 GB reserve after the Jan 1 UTC reset and keep production sourcing paused until explicitly authorized.
2. Wire an approved bounded MCP `get_job` resolver (or keep JEH in discovery-only hold) before activating Jobs Every Hour for delivery.
3. Verify live outbound access to `api.yubhub.co`, `feeds.yubhub.co`, `jobseveryhour.com`, and `pegel.berlin` (note Cipher's earlier curl timeout on `pegel.berlin` from proxy).
4. Review `feat/free-index-farro-terms-gated` separately once Farro provides explicit commercial reuse terms for `/v1/jobs`.
