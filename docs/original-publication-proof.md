# Exact original-publication proof (inactive)

For a new internal batch path, explicitly pass `original_publication_proofs`
on `DailyBatchRequest`; absence keeps legacy behavior and serialization
unchanged. An empty tuple holds every candidate as unproved. No existing
profile, provider, command, or workflow opts in in this patch.

An upstream verifier must provide a timezone-aware original time, review
time, evidence reference and the exact JobSift job ID, provider route and
posting ID, canonical posting URL, and current content fingerprint. The
reference is provenance for inspection, not an automated attestation.
Only the direct original field from the exact Greenhouse job or an
independently verified employer first-publication record qualifies. Never
build proof from normalized `Job.posted_at`, retained data, first discovery,
a URL, a republish timestamp, or an update. In particular, Greenhouse
collector metadata may have been hydrated from retained data. A
provider-specific verification/admission caller remains a separate rollout
requirement. Ashby's public `publishedAt` is last publication and never
satisfies this contract by itself.

Selection and the new-append gate apply the same predicate: hold absent,
wrong-job, wrong-version, or later-obtained proof; enforce no more than
72 hours. A shorter existing bound is respected. Both Sheet publishers check
again after their final destination read and just before sending any new
append; CSV checks immediately before replacement. The cutoff applies to
submission, not to when a remote server acknowledges it. If the final check
blocks before writing, release the unsent journal. If the write may already
have happened, an exact after-image can still reconcile once without a
second append; an unchanged read does not prove a write never happened.
If cleanup's commit is uncertain, keep the outcome unresolved rather than
writing a new failure state or attempting another append.
This does not retroactively change pre-existing legacy batches.

The separately typed, explicitly scoped `ashby_publication_proofs`
request field supports a different approved authority: the employer's
actual latest publication event plus exact open-form control evidence.
It never populates or relaxes `original_publication_proofs`. Without the
explicit Ashby scope, the existing original-date gate still holds an
Ashby job with only `publishedAt`; all other providers' original proof
semantics are unchanged. A batch with both explicit fields applies the
Ashby-specific authority only to Ashby, preserving the original gate for
the other candidates. The same strict append-time checks apply.

### Explicit Gem employer-publication proof (unconfigured)

The additional `employer_publication_proofs` field contains discriminated
provider-specific proof types. Existing original-publication and Ashby receipt
JSON is unchanged when this new field is absent. Gem alone is mandatory under
the new field: even an ordinary caller omitting it cannot select a Gem job.
An explicitly trusted, in-process preparation-only caller may supply an
exact Gem proof; the scoped isolated Headcount runner accepts an explicitly
provided set of reviewed board coordinates, default empty. No existing scheduled
runner, registered board, deployed setting or CLI automatically opts in.

Gem's documented public detail API supplies precise `first_published_at` for
one post (not immutable first-ever parent vacancy age), separate from creation
and editing times. Its hosted `absolute_url` is the only exact application
route accepted. An invisible, malformed, JS-only, cross-vacancy, closed or
unproven form is not accepted. The common GET-only visible-form probe does
not submit applications. A candidate also needs strong role/remote/regional
fit and exact post, internal job and requisition identity; known changed
timestamps, content edits, parent aliases, closed records or prior delivery
are held. Existing receipt JSON retains parent identity when available, and
the same writer-lock gate checks known history at prepare and before append.
The current Gem verifier remains conservatively US-only, requires consistent
creation/publication/update ordering (old draft creation alone is not stale), and does not admit company
boards or infer new vacancy identity from a missing record.

All positive receipt and form examples introduced here are disposable
synthetic fixtures. The earlier archived Gem posting was stale; no currently
open employer form has been established. A pruned prior observation never
recorded in a proof receipt may have lost parent metadata; complete historical
lineage and a durable authorized cross-process proof handoff are NOT proved
by this implementation. Real account authorization, representable current
employer form, parent-history coverage and production activation remain
separate gates. Do not enable scheduled live sourcing or ordinary auto-release
from this capability.

### Explicit Workable employer-publication handoff (unconfigured)

The existing Workable collector has a default-off, in-process observation
callback for a uniquely identified widget row and the **same already requested**
official detail response. Normal collection and its bounded detail budget are
unchanged. No new board request is made by publication verification. The caller
must have obtained a current exact board-qualified widget observation in the
same authorized process; a boardless index link, guessed board, duplicated
widget, stale/missing response, changed publication day, or unrelated detail
does not qualify.

This evidence can enter the same shared proof pipeline only after verifying the
precise employer detail `published` instant agrees with the corroborated
widget day, the employer explicitly lists the vacancy as public, the strict
role/region/remote matcher passes, and the exact vacancy page provides a real
visible same-board application anchor. One bounded vacancy GET and the
existing GET-only exact form probe use the caller's remaining explicit
request budget. A missing or client-rendered-only form, redirect to another
posting, closed position, stale time or known posting edit/duplicate remains
held. The currently documented changed-day widget history cannot prove a
genuine repost, so it is not approved merely by a newer detail date.

The `workable` discriminated employer proof binds that precise employer time,
content, exact route and form plus the observed widget/detail/vacancy hashes.
A native row reporting the same conservative day and unchanged exact content
can be refined to this precise observation without assuming a new job. A
proof-staged identity retains a required-proof marker across native collector
updates and retained compacted rows; losing the detailed current evidence
invalidates the previous proof and a legacy caller cannot publish it without
a new typed proof. Ordinary existing Workable canary rows are unchanged. The
existing registered-profile canary and independent publication opt-ins still
gate preparation and release.

The trusted proof is an in-process input to the existing publication-only
preparation bridge; it is not recovered from index payloads, environment flags,
or arbitrary submitted IDs. Separate scheduled workflows do not currently
materialize that trusted widget/detail observation and proof handoff, so no
automatic Workable capture/proof route is activated here. The shown positive
observations and form responses are synthetic. The two actual earlier
Headcount boardless examples remain held. Real employer account scope and
permission, current exact form evidence, cross-process evidence transport,
and release still require separate verification; no live setting changed.

### Explicit Teamtailor employer-publication proof (unconfigured)

Teamtailor adds a distinct discriminated authority to the same shared proof
collection. Both precise employer-page `datePosted` and
`article:published_time` must agree; `article:modified_time` is edit metadata,
not a freshness substitute. Date-only, offsetless, stale, contradictory or
expired ads remain held. A precise inclusive 72-hour boundary is allowed only
for the explicitly scoped publication path; ordinary private Review behavior
does not change.

A bounded exact employer-page GET must bind the board, numeric posting ID,
slug, hiring organization, explicit applicant countries, direct remote status,
strong role match, and a visible exact same-slug `/applications/new` anchor.
An absent, hidden, external or competing form anchor cannot be invented. The
existing GET-only visible-form verifier must then observe controls on that
same posting; the proof binds both page and form hashes. No form POST, alternate
guessed routes or new board downloads are performed. The typed proof is
mandatory for Teamtailor at shared preparation and final append; a legacy
batch or unjournaled CSV path cannot deliver it without authority. Both
eligible US and Europe fixtures use the normal regional brief and shared
history/receipt behavior.

Only previously observed exact posting conflicts or same-board exact-content
copies can be held as known aliases: the public employer page exposes no
durable parent requisition ID. Known same-ID date/content changes, closed
rows, and prior selected/uncertain delivery receipts are checked again under
the shared writer lock. No complete unknown parent lineage is inferred.
The newly scoped in-process Headcount proof branch defaults to an empty board
set. The existing ordinary encrypted Review route, scheduler and live
registrations are unchanged, and the cross-process production handoff remains
unconfigured. All positive examples are synthetic; the earlier actual archived
Teamtailor ad had a stale original publication despite a recent modification.

### Sticky Ashby staged-identity boundary

Successful explicitly authorized Ashby employer-publication and application
verification marks only the staged exact identity with the existing
`employer_publication_required` metadata bit. Native Ashby observations not
previously staged with this stronger proof retain their existing policy.
The marker requires `AshbyPublicationProof` (not an original-publication
assertion or an omitted proof) at selection, Review, and final append. The
legacy unjournaled delivery path checks the stored marker, even for an older
caller object without it.

Native single and bulk refresh preserve the marker. Invalidation and stale
retention preserve it on the existing compact closed identity row and remove
descriptions. An unselected staged identity must also retain this compact row;
otherwise pruning would make it possible for a later native observation to
bypass the stricter authority. No new database/table or schedule is introduced.
The disposable fixture compacted the marked payload from 1,866 to 1,063
UTF-8 bytes; the bounded identity read requests only the marker scalar, not
stored descriptions. Existing native unmarked Ashby delivery, actual employer
republication rules, closure and duplicate/history guards remain in force.


## Prospective exact Greenhouse vacancy-pair hold

A conventional global employer board response may supply both an exact
positive numeric `internal_job_id` and a nonempty exact `requisition_id` on a
public posting whose board and numeric ID match the hosted URL. Retain only
the digest of that pair in existing posting metadata. No extra detail fetch,
backfill, group union or inferred employer identity is needed. A single
reused ID, partial proof, custom URL or regional hosting is not authority.
Thin refreshes preserve the previously observed digest; a contradictory
same-post observation is a hold rather than a replacement.

When different public posting IDs on the same exact board share the pair,
hold them and any same-board sibling in their existing delivery group before
choosing a representative or publishing. This is an ambiguity hold, not a
claim that the pairless sibling has that exact pair. Recheck in the
existing finalization lock. A confirmed prior Sheet after-image can still
reconcile without another append. Uncertain old journal recovery and
ordinary source freshness/date rules are unchanged. Existing registered
publisher callbacks supply the immediate append-time recheck. The legacy
selection path also checks stored collisions, not caller metadata alone.

Unexposed stale postings follow normal pruning. Retain a compact pair
witness for a delivered/uncertain existing group or a contradictory
same-post observation, even if an older generic sibling owns its receipt;
do not keep descriptions for that witness. This is prospective evidence
only, not a complete source-wide historical alias reconstruction or proof
that previously unknown aliases are distinct. Existing generic group
construction and archived first-ever dates are not changed.
