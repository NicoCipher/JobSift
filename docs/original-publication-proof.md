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
72 hours, including at actual append. A shorter existing bound is respected.
This does not alter exact already-appended receipt reconciliation or apply
retroactively to pre-existing legacy batches.
