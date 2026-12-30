# Incremental employer-board collection

The ordinary inventory refresh keeps the existing collector, artifact fan-in,
storage, matching and delivery paths. Its incremental switch and checkpoint
remain separate from the sourcing schedule. No provider is promoted by this
change. Headcount job-first discovery is independent.

| Provider | Employer traffic during an unchanged run |
| --- | --- |
| Greenhouse | One public `content=false` board index when a recent full observation seeded reusable posting revisions. The provider's timezone-aware `updated_at` and indexed title, location, URL and original publication must still agree. Changed/unknown rows use exact posting detail when it carries the same matching evidence as the board. High churn or insufficient evidence falls back to the existing full collector. |
| Ashby | A complete public board response can seed a conditional GET **only if** it carries a valid strong ETag. The provider's matching 304 has no response body. Without a validator, this public API is board-level; use the normal board JSON. |
| Lever | Same conditional rule, but only when one short page proves complete coverage. A first-page validator cannot establish that other pages are unchanged, so larger boards continue bounded page collection. |
| SmartRecruiters | Existing paginated public index, identity/age filtering, then exact details. The release date is publication evidence, not by itself proof that details are unchanged. |
| Workday | Existing employer index and role/age shortlist when production bindings are present; exact details still supply authoritative publication and eligibility. Relative `postedOn` text and a posting URL are not revision evidence. Existing incomplete-index fallback remains. |
| Workable | Existing canary reads the widget index once, groups repeated location rows by shortcode, and makes budgeted exact detail reads for potentially fresh candidates. A calendar day alone is not proof of unchanged details. No change to activation or delivery. |
| Pinpoint, Breezy HR, Gem, Personio, Teamtailor, Recruitee | Review-only under the current runtime tiers. The production optimizations above do not launch or promote them. |

If Greenhouse's entire lightweight index omits publication dates and must
fall back before any detail reads, the committed successful full capture
can suppress that futile extra index request for 24 hours. The next run uses
the existing full retrieval directly, never a guessed publication date. A
same-input fixture measured two requests and 1,281 body bytes versus one
request and 851 bytes; real coverage and savings depend on board revisit
frequency and payload dimensions.

A 304 or a retained posting reference must match the committed checkpoint.
After 24 hours the next targeted check reads the full payload instead of
using the shortcut. HTTP errors and partial/filtered coverage do not prove closures.
Unchanged recent jobs get scalar seen/verified updates and inventory membership
under the existing writer lock, not a rewritten description or payload. A warm
reference to an absent or closed inventory row cannot reopen it or assign it
membership. The run is marked partial, closure is suppressed for the affected
board, and the board returns to the normal full fetch on the next run. A
checkpoint advances only after persistence succeeds.

Runtime integration tests use mock HTTP responses, a disposable inventory
and a checkpoint reload between runs. Greenhouse returned 3,203 vs 111,363
response-body bytes with eight recent jobs, and 34,964 vs 1,224,724 bytes
with eight recent and eighty known older jobs. Inventory membership was
unchanged. The mocked strong-ETag Ashby and single-page Lever board variants
returned zero body bytes instead of 19,661 and 19,615 respectively. Those
fixtures prove conditional behavior, **not** that every live provider serves
validators or that production transfer will fall by those amounts.

A future production provider needs both the shared adapter contract **and**
a collector-to-fan-in runtime test. Test warm/cold behavior, freshness and
matcher parity, retries and coverage; if there is no authoritative cheap
change signal, document the actual fallback rather than treating an ID or
posting date as a revision.

A Greenhouse exact detail can omit office, department, metadata or content
evidence needed for equivalent matching. When a detail independently agrees
with the exact index identity, revision and publication but lacks that shape,
and an authoritative complete full fallback commits, remember the observed
detail-shape miss for at most 24 hours. Unchanged boards still use the cheap
index. If the next warm index needs changed details during that interval,
go directly to the ordinary full representation instead of downloading a
known-incompatible detail first. Ordinary bulk reads, incomplete coverage or
failed persistence do not extend the hold; the next eligible check after
expiry can reconsider the detail shape. This is a transfer shortcut only:
no new publication assumption, closure rule, or collector activation.

SmartRecruiters' 26-hour incremental overlap now suppresses only an
already-retained observation of the same publication. Unseen postings,
ledger-only identities without an active payload, and changed employer
publication timestamps inside the 72-hour window receive the ordinary
exact detail. Older positive release dates remain excluded; an unknown
date still requires exact detail or fails the existing age gate. No
publisher/repost assumption, closure inference, or delivery proof changes.

Greenhouse normalizes and includes retained eligible employer publications
through the same inclusive 72-hour window. A matching warm revision in
that window is retained without a detail request. Ledger-only identities
or new rows still require exact observation. Date-only, offsetless and
non-ISO wire values do not establish publication time; a previously known
positive timestamp is not substituted for an explicitly malformed value.
No new eligibility, closure or delivery rule is introduced.

A complete provider response can correct an earlier publication timestamp
backwards or omit a usable date. The checkpoint now keeps the exact
currently observed date for retention and conditional board membership;
an optional older record's highest proven timestamp is retained only for
repost detection. Restoring that same previously known date is not a
newer release. The existing freshness gate and stale-payload retention
continue to apply. In the offline ETag replay, a corrected-stale Ashby or
Lever board returned zero warm inventory memberships and zero response
body bytes, both before and after its stale payload was pruned. This
does not establish live ETag availability. Legacy checkpoints acquire
the exact observed token on their next ordinary full board response.

Workable's legacy native collection still requires a whole UTC publication
day to be inside the freshness window. The explicitly authorized exact
publication observer may additionally hydrate a unique widget row on the
cutoff day, where a precise same-day employer detail can be inside the
inclusive 72-hour limit. Ordinary eligible details retain first priority
and the existing detail/claim cap; older calendar days and default native
calls do not gain requests. In a disposable reserved-canary replay, an exact
72-hour posting changed from one widget request with no selected job to
widget, detail, vacancy and form GETs and one selected shared Review item.
A one-second-stale or unknown detail stopped before the vacancy/form GETs.
A retained delivered identity prevents a later exact proof from bypassing
history even if its full payload is absent. The old-created/recently
refreshed public date remains held: without authoritative employer
publication-event evidence, a deliberate date refresh cannot establish a
genuine reopen or remove a known-copy/previous-delivery hold.

Greenhouse URL validation also precedes incremental retention. The
employer-supplied application URL may use a hosted board/post path, an
explicit hosted embed board/token, a documented exact numeric hosted
route, or an employer-configured custom location. The custom
`gh_jid` must agree with the requested posting when present;
unbound generic landings and conflicting/duplicate selectors are held.
See the provider's [hosted URL](https://support.greenhouse.io/hc/en-us/articles/360020561392-Job-post-URL-for-Greenhouse-hosted-job-posts)
and [non-hosted URL](https://support.greenhouse.io/hc/en-us/articles/360020774051-Job-post-URL-for-non-Greenhouse-hosted-job-posts)
documentation. A faulty warm index cannot reuse a revision, advance the
board checkpoint or close a missing sibling. The shared selection and
fresh append checks also hold prior numeric-ID records with unbound
links; already-confirmed append recovery remains unchanged. No extra
HTTP requests or constructed application URLs are involved.
