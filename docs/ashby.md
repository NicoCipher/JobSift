# Ashby public collector

`AshbyCollector` implements the existing `JobCollector` protocol. Each CLI invocation
collects one target through the existing persistence, dedupe-v1, deterministic-v5
matching, client delivery history and five-column CSV pipeline.

Official contract reviewed 2026-09-05:
https://developers.ashbyhq.com/docs/public-job-posting-api

Public request: `GET https://api.ashbyhq.com/posting-api/job-board/{board}?includeCompensation=false`.
No authenticated ATS API, candidate endpoints, HTML scraping, or applications are used.
Default timeout is 15 seconds with two bounded connection retries, as in Greenhouse.
HTTP rate-limit responses are classified, not retried in a polling loop.

## Identity and source evidence

Use a valid nonempty provider ID token when supplied. Otherwise accept a UUID in the
board-scoped `jobs.ashbyhq.com/{board}/{uuid}` job URL. Unknown future non-UUID URL
formats without provider IDs are quarantined, never identified from titles or hashes.
Internal identity is UUID5 over `ashby:{board}:{source_job_id}`, matching the existing
source/board/provider convention. Provider ID and identity mechanism are recorded.

The normalized job URL remains canonical. Prefer the supplied application URL only
when it matches the same HTTPS Ashby board and posting UUID at the observed
`/application` route; otherwise export the exact provider vacancy without deriving
an application link. This is link identity evidence, not a form-acceptance probe.
Plain description is preferred unchanged
and untruncated; existing HTML cleanup supplies the fallback. Original HTML is kept.
`publishedAt` is `posted_at`; `updated_at` remains unknown.

Country evidence comes from the primary structured address, secondary structured
addresses, and per-location text fallback. Primary nested postal addresses and both
documented flat and observed nested secondary addresses are supported. Known country
aliases/codes are canonicalized explicitly. Other named country values are retained
as direct source evidence; unknown short codes and recognized regional labels are not
expanded. Text fallback uses the existing bounded normalizer. Structured evidence
wins over conflicting text for the same location. Multiple countries remain a set.
Raw addresses and primary/secondary location names remain in the metadata allowlist.

`workplaceType` wins over `isRemote`: Remote/Hybrid/OnSite map directly. An unknown
new workplace enum stays unknown. Only absent workplace type permits `isRemote=true`
to establish remote; absent flags permit existing conservative textual classification.
`isRemote=false` alone does not distinguish hybrid from on-site.

FullTime/PartTime/Contract/Temporary/Intern map to the corresponding canonical types.
Other values remain unknown and are preserved in metadata. Department maps directly;
team stays a separate metadata fact. Parsed optional source fields are explicitly
allowlisted; unknown fields, compensation and candidate/application objects are dropped.
Fingerprinting covers descriptions and normalized/source evidence including country,
work mode, URLs, team, and publication changes; it does not manufacture update timestamps.

## Failure and skipped-posting semantics

404 = invalid target; 429 = rate limited; 401 = authentication failure. 403 is rate
limited only with retry/throttling evidence, otherwise forbidden. Other unsuccessful
HTTP statuses, including 5xx, are provider errors. Transport errors are network
failures. Invalid top-level JSON/schema is a parse failure. Bad individual records
produce partial results with valid jobs preserved and validation errors without raw
input dumps. Explicitly unlisted postings are skipped before normal discoverable-job
validation. `last_counts` reports received, normalized, quarantined and skipped counts
without modifying `CollectionResult`. A valid empty board remains successful.

## Reproducible evaluation

The frozen September 3 cohort is `validation/ashby_production_v1/cohort.csv`. Small
preserved ClickHouse, Supabase and Sentry payloads are test fixtures. The complete
archive is external; cohort hashes identify each original board payload.

Run `python -m validation.ashby_production_v1.evaluate --phase offline` against those
external files. It uses a mocked HTTP transport with the production collector, not
the previous ad-hoc normalizer. Fresh board databases preserve all normalized postings.
The offline gate requires 797 raw/normalized postings, zero quarantines and 15 successful
boards. It is an ingestion gate, not a demand to reproduce old normalization mistakes.

After publication, run the same driver with `--phase live --commit <published SHA>`.
The manifest freezes cohort, commit, code hashes, brief hash, versions and timestamp
before any request. Raw responses and independent databases/CSVs are saved per board.
Both phases refuse to overwrite prior results. This is bounded evaluation tooling.
The `job-scout source --plan ...` command provides bounded multi-board operator
runs; scheduling remains intentionally out of scope.

The offline run delivered one ClickHouse federal support role. Compared with the old
ad-hoc replay, explicit remote source evidence changes that role from review to strong;
explicit Hybrid changes another ClickHouse role from review to reject. All matcher and
dedupe source bytes remain frozen. Citizenship restrictions remain a human decision
under this operator-style brief.

## Optional exact employer-backed uncertain Review

Ashby's public endpoint is a board list, not an exact-posting request. Its
documented `publishedAt` means latest publication; it cannot prove original
vacancy age, and a supplied application URL does not prove form acceptance.
Accordingly the optional targeted fallback never inserts verified inventory
or delivery rows, never declares a missing posting closed, and never ingests
unrelated board jobs.

The normal discovery CLI's `--enable-ashby-board-review` requires explicit
Headcount discovery and an authorized existing private Review scope. The
board must already be in the admitted registry; no employer is inferred
from the index. A disposable verification can explicitly pass one or more
`--ashby-review-board BOARD` options (at most three). Both are disabled by
default. The shared per-run observation caches at most three public board
GETs, with at most 4 MiB and 1,000 rows per board; no redirects, credentials,
form submission, or repeat fetches. Each actual GET consumes existing
employer request capacity, including regional sharing. HTTP throttling
stops new board requests.

Only the requested canonical board and UUID can qualify; duplicate or
contradictory identities, unlisted/unknown, stale/undated, or nonmatching
roles/workplace/countries remain held. The existing normalizer and strict
brief matcher check official employer fields. Qualifying rows use
`ashby_public_board_latest_publication` evidence in the existing encrypted
Review store, with both original-publication and application-acceptance
flags still false. A stronger observation can replace an existing
index-only uncertain item but cannot extend its expiry or count as a new
link. A disposable rehearsal reports employer-backed uncertain Review
counts separately from its eligible verified Review selection.

The preserved employer excerpts in `tests/fixtures/ashby_audit_examples.json`
provide only three historical job records, not the full archived boards.
Each is held by the actual strict matcher in the offline replay; no real
new eligible link is claimed. Positive bounded-path and budget tests use
synthetic employer responses.

## Explicit employer publication-event proof (inactive)

An explicitly selected owner policy accepts an actual Ashby publication or
republication event within 72 hours, not an index update, ordinary content
edit, or first-seen time. The official
[Job Postings API](https://developers.ashbyhq.com/docs/public-job-posting-api)
defines `publishedAt` as the latest publication, and
[Reporting on Job Postings](https://docs.ashbyhq.com/reporting-on-job-postings)
distinguishes creation from publication. It does not prove the first-ever
vacancy date. No paired employer observation here proves that every
ordinary edit, deadline extension, or third-party refresh leaves that
field unchanged; known same-publication edits and conflicting retained
observations fail closed.

Optional disposable verification takes
`--accept-ashby-publication --ashby-review-board BOARD` and reuses the
bounded board observation. It requires a supplied exact
`jobs.ashbyhq.com/<board>/<uuid>/application` URL. Only a bounded HTTPS
GET with visible candidate controls on that exact route (or a same-job
redirect) can supply a scoped `AshbyPublicationProof`. JS-only, absent,
ambiguous and unavailable controls remain uncertain Review; explicit
closure stays held. The form URL and SHA-256 are bound to exact current
posting identity, content fingerprint, official published time and
observation time. This is evidence of form controls, never of successful
submission, and expires after six hours or the 72-hour publication limit,
whichever arrives first. No application is submitted.

The existing `DailyBatchRequest.ashby_publication_proofs` field is opt-in
and distinct from original-publication proof. Explicit empty scope holds
all unproved Ashby jobs without changing other provider policies. It uses
the existing selection, evidence digest, owner Review, history,
cross-region duplicate protection and strict final append/reconciliation
checks. The real normal `live_runner.run_once` may accept explicit typed
proofs from a trusted in-process verifier during shared-inventory
preparation only, never by accepting arbitrary index or job metadata.
This is not wired to normal scheduled source discovery or profile release.
There is no durable trusted cross-process proof handoff: ordinary board
refresh can overwrite metadata, and legacy batches do not guarantee this
proof gate. Do not persist or activate the new verified source path until
that authorization and provenance bridge are established.

Ashby's [Integration Partners policy](https://developers.ashbyhq.com/docs/integration-partners)
does not support aggregation via the public posting API. User policy approval
is not provider permission; dedicated partner feeds require a provisioned
integration and employer opt-in. Nothing here expands access or authorizes
live requests.

A previously closed or possibly closed posting can reopen only when the
new official publication strictly follows both its old publication and
its recorded closure/observation, and the exact application form passes
the observation check. A known delivered exact or equivalent identity
cannot reopen through this path. The staged job and match are committed
together under the existing shared writer lock, with the same prior-state
predicate checked again after the form GET. An intervening newer closure
therefore blocks staging rather than being overwritten. No additional
provider request occurs inside the writer transaction.
