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
