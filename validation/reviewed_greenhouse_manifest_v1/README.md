# Reviewed Greenhouse ownership evidence (offline only)

This fixture-driven validator checks a proposed handoff beyond the fixed
five-board cohort. It does not get a URL, open a database, create a queue row,
reserve capacity, health-check a source, admit a board, or produce a job.

Call with the exact approved manifest bytes, its SHA-256 from an independent
review channel, the original captures keyed by their hashes, the comparison
identities, and an aware clock. Each entry freezes the exact global root, the
independently reviewed employer authority, the original first-party HTML,
the original official JSON board response, their final observed URLs, statuses,
media types, timestamps and hashes, and an exact hosted posting witness.
The HTML must directly link the board root; an apparent matching company, job
ID, reverse custom-domain URL, EU region or inactive markup is not a substitute.
The exact hosted global witness must occur uniquely on the pinned feed.

The SHA provides integrity only. This offline code cannot establish that a
capture came from the stated server, that the employer owns the domain, that
the reviewer approved the hash, or that the supplied identity comparison is
current. A trustworthy capture and approval channel must establish those facts
outside this module. Never take the approval hash from the manifest itself
or bless reconstructed artifacts. Retain original evidence, approval and
provenance only in the authorized private location; repository fixtures are
synthetic. A manifest expires at the earliest evidence deadline, no more than
48 hours after either capture; reapproving does not extend it.

A future adapter would also need a fresh, authoritative exact/case-alias
membership check under the existing serialized queue controls. The separate
default-off renewal budget guard checks attested remaining capacity, and the
existing health/admission process still owns probe results. This manifest is
not fuel for either of them. No board ownership receipt establishes freshness,
remote eligibility, availability, or permission to deliver individual jobs.


## Review one company-owned Greenhouse application link

From a checkout with JobSift's Python dependencies installed, a trusted reviewer
can inspect a single employer URL with `gh_jid` and its visible Greenhouse
application iframe. Confirm the employer owns the page independently. Preserve
the rendered employer HTML exactly as captured. Open the same allowed-host
Greenhouse application with only its exact `for` and `token` query fields,
confirm the posting and form match, and preserve that exact successful HTML
response. A successful response on a URL with a different query (including a
`b` back-link) is not sufficient to emit the clean URL.

Keep the two captures and the following manifest in the approved private
location, outside the repository:

- Set `schema` to `reviewed-greenhouse-application-v1`. Record aware ISO 8601
  `reviewed_at`, the authorized `employer_host`, the exact Greenhouse `board`,
  and numeric `job_id`.
- Set `observed_iframe` to the exact visible `src` on the captured employer
  page. The owner URL's `gh_jid`, iframe token, and clean application token must
  agree with the reviewed ID; both Greenhouse routes must identify the same
  approved board.
- Add `owner_page` and `application`, each containing the exact observed
  `url`, response `status` (200), `content_type` (HTML), aware `captured_at`,
  and SHA-256 `sha256` of that captured file. The `application.url` must be the
  exact clean route, not just an instance of the same ID.
- Get the manifest's SHA-256 from the independent reviewer who checked ownership
  and the original captures. Do not use an untrusted submitter's approval hash
  or reconstruct a captured file. Evidence expires no more than 48 hours after
  the earlier capture.

```sh
python -m validation.reviewed_greenhouse_manifest_v1.application \
  --review-only --manifest PRIVATE_MANIFEST.json --approved-sha256 APPROVED_SHA256 \
  --owner-capture PRIVATE_EMPLOYER_CAPTURE.html \
  --application-capture PRIVATE_CLEAN_APPLICATION_CAPTURE.html
```

The command prints a single review-only JSON object. `apply_url` is the
exact captured allowed URL. Retain `review_key` in the existing private review
record and, on a later review, pass it as `--known-review-key greenhouse:BOARD:ID`
to suppress a repeat without emitting a second candidate. Input keys only
cover the supplied review records; this is not a production duplicate check.

Missing, changed, stale or mismatched inputs exit with a hold and no candidate.
The command never fetches a URL, stages a job, writes a database or Sheet,
admits a board, or checks live duplicates. Treat the result as a link for
review, not a claim of current availability, original publication, remote
eligibility or no mandatory attendance. Keep the job's original canonical
identity and first-publication evidence separate; this output only supplies
the candidate application link.
