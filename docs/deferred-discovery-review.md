# Private unverified discovery evidence

Needs Review is a read-only part of the existing owner Review view. An Ashby
lead may lack an employer-verified original publication date or proof that
applications are open. Even when the index reports a recent remote opening,
this evidence does not qualify it for verified inventory, delivery, quota or a
Google Sheet. The panel has no release action.

## Default state

The normal release, batch and sourcing paths are unchanged. No production
discovery job receives a Review key or a writer. Neither the Review route nor
the panel takes deferred requests unless the separately gated read-only kind
is explicitly enabled on both the server and the existing Review workflow.
Do not enable the reader or authorize an automatic writer as part of this
code release. The existing source-discovery CLI accepts explicit
`--private-deferred-review-client` and `--private-deferred-review-profile`
flags only with explicit Headcount opt-in and the existing protected Review key.
It resolves the exact registered client before making external requests.
No default workflow passes these flags or gets the key; unattended activation
requires separate authorization to extend that workflow's secret scope.
The default US discovery brief does not authorize a client.


## Manual Workable exact observation

The existing verification CLI also accepts the explicitly selected
`review-workable-exact` command with one canonical approved Workable posting URL,
the existing database path, and an exact registered client and profile. It reads
the same existing protected Review key only when this command is explicitly
requested. There is no new workflow opt-in, canary expansion or scheduled run.

The exact employer detail must be bound to the approved account and shortcode,
public/published, with substantive employer content, strictly matched role and
remote country facts, and a recent aware employer-reported advertisement time.
Old, future, missing or conflicting dates stay out. A known closed or
disqualified exact posting withdraws only that Workable card. The read-only
projection may show its direct employer posting, not an unverified application
form. No original date or acceptance proof is claimed, no verified inventory or
delivery is created, and the command prints only a private-review status/count.

The same observer can serve the explicitly registered Headcount private Review
path only for a separately reviewed account allowlist, empty by default and
restricted to the existing four Workable accounts. The manual and canary
allowlist does not grant this authority. All supplied exact posting/application
URLs and the index source ID must agree on the same shortcode, and the index
needs listed/remote/in-scope evidence without exact contradictions. Two saved
Headcount Workable records identified their shortcodes but supplied only generic
`apply.workable.com/j/<shortcode>[/apply]` links, without employer board identity.
Both are held without redirect resolution or employer-name guesses. No account
may be enabled until exact board-bound identity evidence is established. One
exact request counts against the existing shared
discovery budget; provider throttle and retry hold the page. Explicit matched
negative evidence withdraws only the matching card. No extra requests with
default settings, board queue admission, canary changes, inventory/delivery, or
new workflow. A `single_posting_verifiable` diagnostic counts routing capability,
not publication-ready Workable links.

## Manual Gem exact observation (disabled pending account approval)

The existing verification CLI also accepts `review-gem-exact`. Its exact
Gem account allowlist is empty by default; adding a real account needs separately
reviewed ownership and permitted-use evidence. The path accepts an authorized
profile and one exact official job URL; it never fetches the board, retries,
uses a new workflow, or writes a delivery record. The observed per-post
`first_published_at` must be aware and recent; missing, stale, future or
incompatible creation/publication/update timestamps stay held. The exact
identity and strict US remote match are required. A valid exact adverse
observation or HTTP 410 withdraws that card; a network, rate, malformed or
ambiguous identity response does not infer closure. A per-post date is not
inferred to prove original parent-vacancy age, and the application form
is not verified. This is uncertain Review only, using the existing encrypted
row, expiry, and provider-scoped tombstone. The existing, explicitly scoped
Headcount private Review handler may use the same observer for an otherwise
qualified exact unsupported Gem candidate; it counts the single request inside
the existing discovery budget and leaves Gem out of the board-admission queue.
An explicit identity-bound negative index observation may withdraw only the
matching authorized Gem card, with no employer request; unknown/mismatched
evidence cannot withdraw. A rate, network or server failure holds the page
for retry. With no registered
private store, approved account or compatible exact identity, it makes zero Gem
requests. Direct manual and scoped discovery use the same evidence and store.

## Manual and scoped Headcount Teamtailor exact observation (disabled)

The explicit `review-teamtailor-exact` and registered private discovery path
share the same one-request observer; no Teamtailor accounts are approved by
this release. Only an exact supported hosted job URL with numeric posting ID
can qualify, and Headcount must declare that same source ID. Require a unique
structured JobPosting and matching aware `datePosted` and article publication
signal; a recent modification never refreshes an older posting. Require
explicit remote status and applicant country scope; office locations and prose
cannot widen those countries. A directApply declaration is only a signal, not
proof the form accepts applications. Parent-vacancy publication remains
unverified; private Review only, with exact negative withdrawal, shared
request budget and no board admission, delivery or scheduling.

## Bounded same-table storage

An explicitly injected writer accepts a currently active, managed profile
with the same ready destination, sourcing plan, and exact current authorized
brief. A writer cannot send to a Sheet. Optional storage errors do not interrupt verified inventory, and private database or brief diagnostics are not printed. The separate namespace in
`source_discovery_cursors` uses one encrypted row per supplied profile,
with a 64 KiB read cap, up to 40 candidates, and bounded exact withdrawals.
It does not change existing provider cursor records or install schema.

Private reads recheck the current registered scope and recent catalog status.
Repeated observations do not extend a candidate's visible lifetime; the
client's age rule and six-hour evidence lifetime both apply. Known exact
adverse observations retract evidence; absence from a result page and a
different provider query chunk are not adverse observations. Expired links
are not shown even if maintenance has not run. An explicitly enabled scoped
writer can compact on a later run; expired encrypted identity-only holds
prevent stale replay and are deleted after their bound. Capacity-evicted candidates also retain a replay hold. If the row or hold set cannot fit its cap, the writer closes the private queue with a temporary empty hold, including on first write. Without an enabled
writer, no background deletion is promised. Database snapshots/backups are
not erased by row expiry.

The owner calls the existing Review read action with a separate evidence
kind. It uses the same server-only encrypted transport implementation with
a separate context and a short request/profile ticket. No evidence titles,
employers, URLs, or client names should appear in public logs, summaries or
artifacts. Existing prepared batch Release remains separate.


### Pinpoint exact private Review (default off)

The Pinpoint posting variant UUID is not its parent requisition ID. This
observer is disabled with an empty reviewed-account allowlist. A separately
approved account can use the existing scoped Headcount entry point or
`python -m job_scout.headcountlabs_verify review-pinpoint-exact --database ... --client-id ... --profile-id ... --posting-url ...`.
Both use one exact HTTPS GET of the canonical `/en/postings/{uuid}` vacancy,
no board feed, application submission, inventory writer or Sheet access.
The page must expose one matching structured job, title/description, explicit
remote applicant geography, a timezone-aware advertised opening date inside
the configured freshness limit, and the same-post `/applications/new` anchor.
An application route is not form acceptance. [Pinpoint documents that
reopening changes the opening date](https://help.pinpoint.support/en/articles/2613522-reopening-a-job);
parent publication remains unverified. The typed encrypted card explicitly
records both proofs as missing and expires in at most six hours; it is never
release-ready. An exact confirmed closure or other positive contradiction
retracts its own provider/board/variant card, not an Ashby or Gem peer.
Do not approve a live account or alter existing source registry with this
implementation. No real candidate or production yield is asserted.

### Breezy exact private Review (default off)

Breezy's stable lowercase hexadecimal position code is distinct from its
friendly URL slug. The default private account allowlist is empty. A
separately approved account can use the existing scoped Headcount route or
`review-breezy-exact` with the same explicit database, client, profile, and
exact posting URL arguments. One bounded no-redirect HTTPS GET observes
the canonical `/p/{code}[-slug]` page; no /json feed or board fallback.
Require an unambiguous structured posting bound to the exact code or URL,
strict remote applicant countries, usable title/description, a same-post
`/apply` anchor, and a timezone-aware structured page date within the brief.
Do not substitute the feed's activation date, index date, or date-only hint.
[Breezy distinguishes posting lifecycle operations](https://help.breezy.hr/en/articles/5617327-changing-the-status-of-a-position);
neither the date nor the anchor proves genuine parent publication or form
acceptance. The existing encrypted uncertain card expires within six hours
and an exact closure blocks every friendly slug of the same provider/board/code,
not a peer provider. No account, source, workflow, production inventory,
Sheet or shared Workable/Breezy live canary slot is activated. A fixture
positive is not proof of a real fresh vacancy.

### Explicit Teamtailor source-to-prepared-batch handoff (inactive by default)

The code-only trusted in-process `TeamtailorPreparationGrant` binds one existing
active managed Review profile, exact registered destination and current brief
digest, already reviewed Teamtailor accounts, a short expiry and a bounded
employer-request allowance. No scheduled or CLI invocation currently issues
this grant. The exact employer page and same-vacancy form must both be
verified by the existing typed proof route; uncertainty stays in encrypted
Review. All extra GETs count inside the existing shared direct-request cap.

The scoped source handler stages the verified jobs and invokes the normal
preparation-only runner **before acknowledging the Headcount page**. The
existing `DailyBatchRequest` freezes the typed proofs and existing receipt
scope; no new proof mailbox, secret, table, description copy, publisher, or
Sheet access is introduced. A later independent normal registered Review
release consumes that same batch. Managed Teamtailor scope is rechecked under
the existing writer lock before a new append; a previously confirmed append
can still reconcile if the profile or brief subsequently changed.

Only one unresolved batch can exist for the profile. The first page with
selected proofs occupies that slot; capped or pending subsequent candidates
remain pending for a matching authorized discovery invocation after the
operator resolves the batch. Unselected groups remain pending for a later run
within freshness; the normal runner discards an empty Review batch. This
deliberately limits per-run throughput, and is not a promise of continuous
automatic delivery. Existing unscoped scheduled discovery and delivery
remain unchanged. New scoped proof acquisition requires the explicit grant,
not a cursor, cached metadata, or uncertain Review card by itself.

Pinpoint has an explicitly scoped exact-variant preparation grant using the
same durable managed Review receipt as Teamtailor (one active batch, no
automatic release or new storage). A precise employer-declared JobPosting
`datePosted` and exact listed UUID may supply publication evidence under the
common 72-hour rule only with a separately observed same-UUID application
form, matching country/role, clean history, and unexpired deadline. The
form probe issues only GET to the observed `/applications/new` route;
it checks the form's same-UUID POST action but never submits. No full
`postings.json` board or inferred numeric parent is required. Known
same-ad conflicts, edits, same-board exact-content copies and prior
delivery remain held. Unknown parent-requisition lineage is not proven:
the scoped rule is per exact public advert, not an assertion that distinct
unobserved variants are unique vacancies. Existing allowlists remain empty,
no operational grant issuer or workflow activation is introduced, and
a real fresh accepting employer posting has not yet been independently
validated for this provider. The archived Davies page is stale even though
the separately archived form contains real application controls.

### Mixed provider preparation (inactive by default)

A trusted `PublicationPreparationGrant` binds the existing managed Review
profile, brief and registered destination to an immutable set of exact
provider/account scopes and one shared employer-request allowance. The older
Teamtailor and Pinpoint grants retain their single-provider behavior. The
normal discovery handler can prepare Teamtailor, Pinpoint and Gem candidates
in one invocation and one ordinary `DailyBatchRequest`, without accessing a
Sheet in source preparation. Gem's public exact-detail API, same-post hosted
application form, per-post publication time and internal/requisition identity
are all independently checked. Gem remains limited to U.S. remote; an
European brief does not authorize Gem requests. Existing scoped provider
allowlists are still empty by default and no scheduled grant issuer exists.

The disposable mixed-provider replay used six mocked employer GETs for
three selected U.S. candidates in one batch, and four for two European
candidates with no Gem request. With only four requests available, the
first batch held the remaining Gem lead in the existing page cursor; a
pending receipt blocked any further employer request, and after independent
receipt completion the next authorized invocation needed only the two
Gem GETs. This demonstrates preparation/recovery in a fixture, not real
fresh job volume, live Sheet delivery, or a production activation.

### Explicit scoped Ashby publication handoff (inactive by default)

The same `PublicationPreparationGrant` may include an `ashby` board scope,
but only with the existing explicit Ashby board Review opt-in and already
authorized exact board identities in the registered/admitted source snapshot.
A grant never admits an employer by itself. Ashby shares its existing bounded
board cache with ordinary encrypted Review, including the maximum of three
distinct board captures. A cold exact publication check reserves two request
slots (board and exact form); another posting on a captured board needs only
one additional form slot. All requests count inside the same granted and
existing direct budgets.

Successful Ashby staging requires the existing exact publication and form
proof, uses the sticky staged-identity guard, and includes only selected
jobs in the existing managed Review receipt. A mixed receipt preserves Ashby's
legacy `ashby_publication_proofs` tuple alongside the discriminated
`employer_publication_proofs` tuple for other providers. The final managed scope
and freshness gates recheck both kinds. Source preparation never reconciles or
releases an existing receipt, including another Ashby proof receipt.

Disposable tests observed one board GET and two form GETs for two exact
same-board fixture jobs, and one board/form plus one Gem detail/form for two
providers in one batch. Capped later leads remained pending until the first
batch was independently confirmed. No operational grant issuer, live workflow
or real Sheet activity is introduced, and these results are not real link yield.

### Exact scoped Personio uncertain Review

Personio is a default-off, exact-origin private Review observer only. One
bounded public vacancy GET may expose matching SSR job/company IDs and
a precise employer `published_at` that corroborates the JSON-LD calendar
day. It must also expose an explicit same-vacancy application anchor and
strong role/remote-country evidence. Language EN/DE links are recognized
as aliases only on the identical .de or .com origin; zones are never
interchanged. The existing encrypted Review record retains only compact
identity, times, title, employer and content hash; it never retains HTML,
form/CSRF data, or the description. Known changed same-ID observations,
known exact-content copies while observed in the existing Review snapshot,
prior exact delivered history, stale results and withdrawals are held.
The provider's separate form remains unproven (disabled initial submit,
required inputs and CAPTCHA); no automatic verified release is enabled.
The captured real Personio example is stale. The same shared Review
authorization, expiry and separate uncertain-link policy remain in force.


### Optional-provider fixture coverage

Synthetic tests exercise the shared verification and prepared-receipt path
for otherwise unconfigured employer boards. The fixtures use fictional
accounts, local disposable data and mock responses only. Existing default-deny
behavior is unchanged; there is no live source activation or delivery.
A production equivalent requires separate trusted approval and independent
source, freshness and application evidence.
