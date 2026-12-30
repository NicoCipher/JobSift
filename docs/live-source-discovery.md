# Live Source Discovery + Admission v1

JobSift no longer treats the frozen historical target universe as the only way an
employer ATS board can become production-eligible.

## Safety boundary

Discovery evidence is **not** delivery evidence and is **not** sufficient for
production admission.

The v1 pipeline is:

1. Read one bounded CDX page per supported ATS query from the latest Common Crawl.
2. Parse only URLs that match JobSift's existing canonical provider-coordinate
   contracts.
3. Persist immutable URL-level discovery evidence in Neon/Postgres.
4. Health-check candidates directly against the provider's public API.
5. Admit only targets whose latest direct provider health result is `active`.
6. Expire runtime admission when active health evidence is older than 48 hours.
7. Merge current live admissions with the frozen production registry during the
   hourly refresh planning step.
8. Persist the exact merged parent-registry snapshot with the refresh plan so
   fan-in, coverage reporting, and audit use the same source universe.

Common Crawl is therefore used only for broad target discovery. Job data still
comes from the canonical provider adapters, and all existing freshness, matching,
dedupe, history, retention, client quota, pause/review, and destination controls
remain unchanged.

## Supported discovery patterns

- Greenhouse: `job-boards.greenhouse.io` and EU host
- Ashby: `jobs.ashbyhq.com`
- Lever: global and EU hosts
- Workday: `*.myworkdayjobs.com`
- SmartRecruiters: `jobs.smartrecruiters.com`

The Common Crawl client discovers the latest crawl dynamically from
`collinfo.json`, stores one page cursor per query, and advances by one compressed
index page each run using a deterministic co-prime stride. This spreads discovery
across very large provider indexes instead of repeatedly starting at the lexical
front of every new crawl. Requests are serialized and delayed to avoid hammering
the public CDX service. Transient connection, 429, and 5xx failures are retried
with bounded backoff. A CDX data page that returns 404 is treated as an empty
index page and its cursor advances, preventing one stale/empty block from
permanently pinning a provider query. Malformed payloads still fail closed for
that query run.

## Admission state

Neon/Postgres stores:

- canonical discovered target coordinates,
- first/last discovery timestamps,
- immutable Common Crawl URL evidence,
- per-query crawl/page cursors,
- immutable provider health observations,
- latest health classification,
- current admission state,
- next health-check time.

Health work is bounded without allowing the admission queue to starve. Targets
with active health evidence close to the unchanged 48-hour admission expiry are
checked first. Outside that expiry guard, half of a multi-target health batch is
reserved for never-checked discovery candidates; routine rechecks and retries use
the remaining capacity, and either side may consume spare capacity. A candidate
still enters production only after a direct provider probe returns `active`.

Recheck cadence remains classification-aware:

- active / valid empty: 24 hours
- transient / rate limited / malformed: 6 hours
- restricted: 3 days
- invalid / unprocessable: 7 days

Only `active` targets are runtime-admitted. The 48-hour active-health admission
window is unchanged. Runtime runs and status overlays may specify a narrower
window, never a wider one. Ordinary and explicitly scoped discovery use the
same 300 logical-health-check ceiling; invalid bounds are rejected before
opening the runtime database or making requests. Historical evidence retention
is not changed by these admission limits.

## Scheduling

`.github/workflows/live-source-discovery.yml` runs every three hours and can also be
manually dispatched. It performs bounded discovery and at most 300 provider health
checks per run.

The ordinary workflow stops starting new health probes after 20 minutes of
elapsed discovery-command time, leaving the remaining candidates due for later
checks and allowing completed evidence to flush and the report to finish. This
is a soft stopping point, not a hard timeout for other stages. The existing
30-minute job timeout, request limits, and 48-hour admission expiry remain
unchanged. Reviewed and publication-protected paths do not use this new
ordinary-run option. The aggregate progress artifact records the last phase
and committed health count even if the final report is missing; it contains no
provider coordinates, credentials, or response bodies.

The hourly inventory refresh reads current admissions from the same Neon/Postgres
database. If the discovery workflow is unavailable, previously admitted targets
automatically stop entering runtime after the 48-hour health-evidence window;
the frozen registry remains available.

## Operator commands

Run one discovery/admission cycle:

```bash
python -m job_scout.source_discovery run \
  --database /tmp/jobsift-source-discovery.sqlite3 \
  --base-registry config/source_registries/production_active_v1.json \
  --max-health-checks 200 \
  --output source-discovery-report.json
```

Inspect current discovery/admission state without external requests:

```bash
python -m job_scout.source_discovery status \
  --database /tmp/jobsift-source-discovery.sqlite3 \
  --base-registry config/source_registries/production_active_v1.json
```

## v1 limitations

This version expands the target universe; it does not claim that the existing
hourly provider cohort sizes can cover an arbitrarily large discovered registry
inside 24 hours. Coverage remains measured by the existing refresh coverage
report. Provider-specific scaling should be promoted only from measured runtime
and fresh-yield evidence.

## Optional Headcount Labs role-first discovery

When `JOBSIFT_HEADCOUNTLABS_ENABLED=true`, the existing discovery run shares its
employer-check budget with a bounded indexed search. The free REST allowance
remains capped at 90,000 records per UTC month. The list endpoint retains the
client title, remote and country filters on every page, resumes the same cursor
with its original filters/limit, and uses the last complete search timestamp
as an overlapping `updated_since` watermark. The global unfiltered changes
feed is not used; this avoids spending the record allowance on unrelated jobs.
An incomplete page or a failed verification persistence does not move the
watermark past unprocessed leads.

New list searches request only the [documented response fields](https://headcountlabs.com/docs/filters/)
needed to preserve job identity, employer, role, location, remote status,
currentness and the complete linked-postings array. The representation is pinned
with the existing cursor. A legacy unfinished search (including a pending-page
hash) keeps the original full response until completion or a safe search reset.
Count requests and charged record accounting are unchanged. A projected response
missing a required field holds the page rather than advancing the cursor.

In the disposable replay with 60 synthetic indexed records containing archived
employer descriptions plus one repeated record, list response bodies decreased
from 412,293 to 47,133 UTF-8 bytes (88.6% less). Both runs persisted the same 24
distinct matches, rejected the same 36 unsuitable listings, and charged the
same 61 index records under the mocked contract. This measures response payload,
not live bandwidth or free-allowance savings.

Greenhouse, SmartRecruiters, Workday and Lever leads on currently authorized boards
are verified through exact posting endpoints; a newly discovered board still
requires the ordinary provider health admission before its direct posting may
enter shared inventory. Ashby has board-level fallback; Workable
keeps its independent canary/publication controls. The other review-only
providers are not promoted by this change. Europe without a configured brief
remains discovery-only. Only official ATS facts, fresh age and deterministic
brief matches enter the ordinary retained inventory. The profile runner uses
the same delivery history, gates and journal. Direct discovery never sends
rows to Sheets itself.

The direct verifier and board fan-in use the shared writer lock and hold
older competing observations under it. The board guard reads only newer
identity/timestamp rows for the affected providers, not stored descriptions.
The new path is feature-gated and does not change the workflow schedules.
Production traffic and Sheet yield require a separately authorized run; the
disposable regressions establish routing, not a production volume promise.

### Scheduled scoped publication preparation (default off)

The same existing discovery cron can use a separately authorized recurring
scope, without adding a workflow, cadence, second store, or Sheet writer.
Only the first attempt of an existing main-branch scheduled slot may use it;
`JOBSIFT_SCHEDULED_PUBLICATION_ENABLED` is default-off. The private recurring
policy and digest must both be supplied via separately configured secrets.
The scope pins one registered client/profile/destination, exact brief and
destination digests, existing permitted boards, a UTC validity interval of at
most 31 days, and the existing 2–15 request cap. Missing, expired, malformed,
changed, unauthorized or conflicting evidence fails closed; it cannot silently
fall back to unscoped publication. A scheduled run uses only the first two
hours of its existing slot. The derived grant ID is stable for the entire slot
regardless of policy or profile changes; the existing durable reservation must
win before any discovery traffic. A rerun or replay cannot refill that budget.

The normal registered-profile Review receipt and independent finalizer remain
unchanged. This only connects the supported scoped index provider observation
path to an existing automatic entrypoint. It does not admit new employer boards,
activate live sourcing, authorize a real profile, or prove all provider routes.
No secrets, workflow settings, or production data are changed by this patch.

When the pinned policy independently opts into `board_discovery_enabled`,
Teamtailor can also supply candidates from approved employer RSS listings.
The bounded grant reserves a small part of its existing request allowance for
a rotating group of approved boards (minimum total grant of five), and the indexed path
cannot consume that reserved portion. The RSS is bounded to 100 rows/1 MB and
is not a source of publication or form authority; only a current exact employer
page and independently visible application controls can prepare a candidate.
Both routes share one preparation batch, profile and finalizer. A duplicate
index/feed identity is not refetched; stale hints, contradictory/partial feeds,
wrong regions, closed forms and throttled providers do not qualify. Absence of
an RSS item provides no closure evidence. This is the first direct optional
provider slice, not a claim that the remaining providers or all cold/warm byte
savings are proved. No actual board is admitted and the policy remains off.

The same direct route supports scoped Pinpoint `/postings.json` and Gem public
`job_posts/` lists. One approved provider/board pair rotates per slot within the
same reserved request budget, rather than penalizing a board after one low-yield
run. Pinpoint's list supplies only a role, remote hint and exact posting variant;
its detail slice rotates because the list does not prove publication time. Gem's
precise per-post list publication and internal/requisition pair must agree with
the exact detail response. Conflicting parent aliases, stale list timestamps,
malformed or oversized feeds, wrong identity, throttling and missing visible
forms cannot become verified items. Known indexed coordinates are not fetched
again by the board route. Gem remains US-only until independent regional proof.
The three optional board routes remain default-off with empty real allowlists.

Recruitee's scoped public XML route accepts only the documented XML shape from
the exact authorized tenant, including a single company ID and nonconflicting
reference identities; every candidate still requires independent corroboration
of that company and offer ID on the exact employer page and repeated form
response. Feed-added time is never publication evidence. Only explicit remote
non-hybrid feed hints are considered; the employer's calendar-day proof must
bound the entire publication interval inside the approved freshness window.
The positive XML replay is a synthetic documented-shape fixture, not evidence
that a current real tenant emits that schema. A wrong company/offer, malformed
feed, alternate tenant, stale day, or closed form cannot be delivered. No token,
new API access, board admission, or production activation is involved.

### Verified-only automatic profile receipt (default review)

A private pinned publication policy may explicitly select `delivery_mode` as
`auto` for an already active, exact registered automatic delivery profile.
No actual policy or profile is changed here. The scoped source runner still
only prepares a receipt; it does not instantiate the Sheet gateway or release
an older batch. The receipt's immutable automatic mode binds every candidate
to the provider proof and the registered brief/destination. The ordinary
independently authorized managed delivery runner releases it through the same
writer lock, duplicate/history/quota checks and journal. Mode/status, brief or
destination changes hold a new append; an already committed receipt can still
be reconciled using the existing exact after-image. The default Review receipt
serialization and behavior are unchanged. Unverified candidate or Needs Review
links are never admitted by this option.

The separate committed Workable canary claim can carry the same explicit
verified automatic-profile mode. The default claim remains review-only; a
mode mismatch, expired claim, paused profile or invalid registered destination
cannot opt in. Its existing local-only claimant boundary is preserved; no
production Workable claim issuer or cross-process configuration has been
activated. The disposable reserved widget/detail/form replay feeds the same
managed automatic receipt and independently confirms one fake Sheet append.

Personio and Breezy have an explicit protected preparation path for exact
publication proofs as well as their existing uncertain Review observers.
Personio requires the exact SSR company/post identity and precise `published_at`
corroborated by the structured day, remote office and explicit remote-country
language; Breezy requires a precise employer page posting date and visible
same-vacancy application route, not its list activation date. Both additionally
require a separately retrieved recognizable accepting form and exact hashes,
current registered scope, strong match, and shared freshness/history checks.
Personio known same-company aliases across DE/COM origins are held. Date-only,
unknown, stale, edited-conflicting, hidden, malformed or closed evidence stays
out of verified inventory. Direct board hints use one bounded XML/JSON list,
then the exact same verifier as indexed discovery; list absence is not closure.
Fixtures prove both discovery modes in US and Europe and the shared publisher;
actual employer form shapes/currentness and real board authorization remain
separate release gates. In particular, an undated real Breezy vacancy cannot
be rescued with a guessed date. No live settings or data are changed.

The scoped Workable route permits only board-qualified exact links on both the
existing approved canary and explicit scoped Review allowlists, and preserves
its independent collection/publication/registered-destination controls. It
reuses one bounded employer widget observation for indexed and direct-board
leads, hydrates only precise selected shortcodes, and checks the exact employer
vacancy and form. Conflicting or stale widget/detail evidence is held before
an unnecessary vacancy GET. A boardless index link remains held; the system
cannot guess a company from its shortcode. Synthetic both-route distinct jobs
used seven employer GETs (one widget, two detail/page/form sequences) instead
of downloading the same list twice. The same vacancy uses four GETs once.
The grant budget and protected profile are unchanged; no real board, live
setting or publication credential is configured by this code.

Targeted optional board traversal now sorts exact candidate coordinates and
rotates by the selected board's visit number, not the global eight-hour slot.
A four-board/eight-stable-candidate moving-clock regression reaches all eight
coordinates at both grant caps 5 and 15 without exceeding request limits. The
old same-factor rotation skipped candidates indefinitely. This is fairness,
not a 72-hour coverage guarantee. The count-only report states ideal board
revisit hours (eight hours per stable board group before delays/detail caps) and
flags when that ideal already exceeds the freshness window. Wider direct
coverage needs a measured budget and existing-runtime allocation, not silent
repeated full scans or weaker proof.

A candidate seen in the index but held before any employer request can now
use the separately reserved board budget when its exact coordinate is found
there. The durable prepared receipt acknowledges the same pending index key;
previously attempted, definitively decided or ambiguous candidates remain
excluded. A five-request mixed replay prepares two distinct matching jobs
instead of one without repeating a page or form request. Index-provider
outage still permits the authorized board route within the existing grant.
The reserved board slice is also subtracted from the shared indexed employer
allowance before core ATS verification. A mixed Greenhouse/Teamtailor replay
with five indexed leads and five total employer requests now gives the board
its three authorized requests; the other three indexed leads retain retry
keys rather than silently losing their place. No allocation or cadence grows.

A sufficiently funded existing board slice can also reach two approved boards
in one slot, instead of visiting only one board even when its eligible
vacancy needs just three of the seven reserved requests. Stable groups reserve the minimum
complete proof cost for each board (three GETs, four for Workable); smaller
scopes retain one-board behavior. A throttle on one provider does not suppress
another approved provider in its group. Four-board replay ideal revisit falls
from 32 to 16 hours at grant 15, with all eight stable job coordinates reached
and no increase in the grant or schedule. The ideal metric now counts stable
groups, not individual boards; actual coverage can still be less.

The optional pinned `publication-preparation-recurring-v2` policy can contain
exactly two distinct registered scopes (`region` US and Europe), one shared
`max_requests` limit, and the existing bounded validity interval. It alternates
US and Europe on the existing 8-hour slots without adding any cron job or
request allowance. Each slot has the same repository-wide durable claim ID
as legacy policy, regardless of scope order or policy changes; the chosen
region must match the registered brief before any employer or index request.
The opt-in paired route searches only the selected region in that slot, so
the unselected region's watermark does not advance without its authority. A
new exact publication scope reseeds its recent search once, rather than
inheriting a watermark from an earlier unqualified discovery mode. Board group
rotation uses the logical region visit number and reports the 16-hour regional
stride, not the global 8-hour schedule. Ordinary single-scope policy remains
unchanged. This is alternating regional coverage, not simultaneous optional
publication for two profiles, and actual provider enrollment, registered
destinations, current employer/form evidence and live authorization remain
separate. The policy is not configured by this release.
For this explicit paired mode only, an unchanged, exactly scoped pending-page
marker may survive 18 hours (16 hours to the next regional slot plus its
existing two-hour execution window). The old six-hour marker would expire
before every next regional slot, repeating completed employer checks and
potentially starving pending candidates. A changed scope/page or older marker
restarts safely; the marker is not publication proof and pending vacancies
are still fully verified against the current 72-hour rule. Legacy manual and
single-scope retention remains six hours.

For actual provider evidence before any enrollment, the existing manual
Review source search workflow optionally accepts `optional_publication_scopes`
(one explicit provider|board|country per provider, up to seven, separated by
semicolons in GitHub’s single-line dispatch form or newlines when using the API). This is
not a scheduled or production sourcing path. The isolated diagnostic refuses
remote database configuration, never initializes a production client/profile,
uses the existing board and exact-publication/form verifiers against a disposable
SQLite repository, and never stages inventory or calls a Sheet publisher. It
shares exact employer GET endpoint construction with the runtime fence and
does not follow redirects, authenticate to employers, submit forms, or use the
Headcount API. It uses at most 22 GETs (three per non-Workable scope, four for
an existing approved Workable canary board), selecting one matching board hint
per scope. A blocked or undated job is not a verified job; absence of a match
in this bounded sample is not proof an entire employer is unsuitable. The
summary shows only public employer-post evidence and proven link candidates,
not deliveries or actual delivery-history proof. Mixing this explicit evidence
mode with another discovery mode is refused before any employer request. No
scope or actual live test is authorized merely by adding the code.
The separate isolated `headcountlabs_optional_index_check` mode uses the existing
role-first regional Headcount discovery with a hard 100 free-record allowance
(US and explicitly DE/GB/PL only), shared free-tier preflight and no remote
database. For each of seven optional ATSs it selects at most one exact indexed
vacancy per region (Gem US only, Workable existing canary boards only). Index
publication hints only rank diagnostic samples; the existing employer exact
publication and form proof gates decide validity. A hard 30-employer-GET cap
and exact endpoint fence are independent of the provider counter. No real board
admission or production write; aggregate counts and only fully verified public
links appear in the summary, never raw held lead data. The diagnostic must not
be dispatched without explicit scope and resource approval. Public
scoped board and exact vacancy requests use stateless cookie jars; provider
Set-Cookie responses are not retained or sent back. Explicit Cookie and
Authorization headers remain blocked, as do unapproved URLs and redirects.
Provider throttling or authentication requirements still hold the candidate.
When the primary board group yields no verified candidate and its requests leave
spare room, the same reserved board allowance can check later authorized groups
cyclically, only once per board and never a throttled provider. Preserve the primary
group guarantee and stop spillover once a group yields a verified posting. No indexed
request budget, cadence, scope, or total cap changes.

The protected scheduled publication feature can also consume existing exact
automatic proof receipts on a no-work inventory tick. No cron or logical
cohort is added. When the usual inventory plan reports no new work and the
existing scheduled-publication opt-in is present on main/first genuine
schedule attempt, its planner returns one Boolean existence signal for
pending verified automatic receipts. The optional job, under the same existing
delivery mutation lock, reads at most two exact batch/generation IDs, checks
active profile mode and destination, then reuses the existing quota/history
guard and exactly-once finalizer. No source requests, inventory refresh,
matching, new batch, or gateway when none are ready. This does not release
manual, Review, uncertain, unbound, paused or changed-scope receipts. A
journaled append with lost response may reconcile through the same writer.
A disposable timeline demonstrates a source receipt near the 72-hour boundary
prepared at :43, ordinarily skipped at :49, then stale by the next eligible
:19 inventory consumer; the idle proof path consumes it at :49 with one fake
append. This tests code behavior, not a guarantee of real GitHub execution
delay. The existing scheduled publication opt-in stays unconfigured/off; no
production activation or scheduler setting is changed.
