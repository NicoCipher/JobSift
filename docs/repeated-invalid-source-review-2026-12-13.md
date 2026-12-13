# JobSift repeated invalid source review: Dec 13, 2026

Read-only evidence. Does not admit a board, retire a source, mark any job
closed, change refresh quotas, or permit publishing.

## Replayed inventory evidence

Ran the existing `scripts/audit_persistent_invalid_targets.py` against three
independent report archives, downloaded for exact runs and SHA-256 verified:

| Run | Artifact | SHA-256 |
| --- | --- | --- |
| [#176](https://github.com/NicoCipher/JobSift/actions/runs/48969056549) | 16615130867 | `e843efcf68822c4b5f6c53538bd6e2da61faaa0d8563858962817c7dc8e14f8e` |
| [#177](https://github.com/NicoCipher/JobSift/actions/runs/49017675652) | 16635411738 | `f58f784d2f947aad521dd8d279c3d269105d4576d032ff1ba015eb3edc7caea2` |
| [#178](https://github.com/NicoCipher/JobSift/actions/runs/49115637251) | 16677250882 | `04d508ac79bef03fedfb42d929338537a518ee65573bd9a9df1bb436a8cae3b1` |

62 exact source/target identities were `invalid_target` in every run:
33 Greenhouse, 20 Ashby, 9 Lever. Limit this result to the supplied cohorts.
It is not evidence that 62 employers stopped hiring. #178's collection was
partial and its logical cohort did not advance even though retained delivery
released one confirmed row. This review does not change that result.

## Verify the route, not just the employer name

Checked the exact old Greenhouse listing API path and the new public Ashby
job-board API on Dec 13. Compared unique posting IDs against actual current
employer HTML, not just an indexed search result.

| Employer | Old endpoint | New public feed and ownership | Recommendation |
| --- | --- | --- | --- |
| Hightouch | [`greenhouse:hightouch`](https://boards-api.greenhouse.io/v1/boards/hightouch/jobs?content=true): 404 | [`ashby:hightouch-inc`](https://api.ashbyhq.com/posting-api/job-board/hightouch-inc): 200, 81 distinct feed IDs, all 81 present in the [employer's careers HTML](https://hightouch.com/careers). One earlier individual listing from research returned 404; the current feed supersedes that example, not the individual job's status. | Strong candidate for a scoped route-replacement rehearsal. |
| Apollo.io | [`greenhouse:apolloio`](https://boards-api.greenhouse.io/v1/boards/apolloio/jobs?content=true): 404 even with indexed Greenhouse pages | [`ashby:apollo`](https://api.ashbyhq.com/posting-api/job-board/apollo): 200, 28 current feed IDs, all 28 found on the [employer's careers page](https://www.apollo.io/careers). | Strong candidate for a scoped route-replacement rehearsal. Do not touch the different `ashby:apollo-graphql` coordinate or infer employer identity from the abbreviated company hint. |
| TrueLayer | [`greenhouse:truelayer`](https://boards-api.greenhouse.io/v1/boards/truelayer/jobs?content=true): 404 | [`ashby:truelayer`](https://api.ashbyhq.com/posting-api/job-board/truelayer): 200, 5 distinct listed IDs. Branded [ATS posting](https://jobs.ashbyhq.com/truelayer/e4d0c6ad-7a01-4c5d-aef5-d4b75292c48a) opened, but the [employer's careers page](https://truelayer.com/careers/) points to LinkedIn and did not contain the feed IDs. | Hold as a lead until a stronger employer-to-feed binding is verified. Do not count these as fresh remote jobs. |

The static registry on `c9fada8b8be201dbf82434153a09d5cf5ddc78f6`
and #178's [parent-registry artifact](https://github.com/NicoCipher/JobSift/actions/runs/49115637251/artifacts/16677315281)
contained the three old routes, not these three new exact Ashby identities.
`ashby:apollo-graphql` was separately present. An earlier checked registry is
not authority to mutate the current online admission store: recheck the latest
overlay and check stable employer identity before a proposed release.

## Gate for any follow-up implementation

1. Confirm old/new on time-separated independent observations. Put approved
   candidate routes through the existing source discovery and admission path
   with the employer URL association, not a hand edit of the generated
   production registry or a global disable rule.
2. Rehearse the exact reviewed old/new pair in isolated inventory. Keep
   historical jobs, publication keys, delivery journal, and the old board's
   provenance. Moving a board does not prove that an individual job closed.
3. Do not assume [Ashby's `publishedAt`](https://developers.ashbyhq.com/docs/public-job-posting-api)
   is the original post date. Recheck the original date independently,
   plus exact region, remote eligibility, application and cross-source
   duplicates before any delivery. Review how the existing collector maps
   this field before allowing newly admitted boards to publish.
4. Require separate approval for production admission or retirement of an
   active route. Verify whether the proposed changes actually reduce repeated
   invalid fetches and improve healthy completion without increasing spend.


## Exact collector shadow and newest admission check

At 14:10 UTC the existing Ashby collector from exact main was run over captured
public response bodies using an in-process mock transport, with no open
network path from the collector and no persistence or publisher call.

| Exact board | Received / normalized / unique | Within 72h by `publishedAt` only | Original dates verified |
| --- | ---: | ---: | ---: |
| Hightouch `hightouch-inc` | 81 / 81 / 81 | 3 | 0 |
| Apollo.io `apollo` | 28 / 28 / 28 | 0 | 0 |
| TrueLayer `truelayer` | 5 / 5 / 5 | 0 | 0 |

The raw feeds contained only `publishedAt` as posting-time evidence.
[Official Ashby semantics](https://developers.ashbyhq.com/docs/public-job-posting-api)
describe last publication, whereas the pinned collector copied that value to
`posted_at`. Normalization success, current public listings, and a last
publication in the window are not proof of a fresh original posting.
Do not admit these replacements to the publishable shared inventory without
a date-evidence hold, or simply relabel the three Hightouch timestamps fresh.

A subsequent [source-discovery run](https://github.com/NicoCipher/JobSift/actions/runs/49118075577)
checked 300 existing targets, admitted zero new targets, and reported the
full 894-target dynamic overlay. None of the three new identities was in it.
Common Crawl returned 504 twice and its circuit breaker skipped seven
remaining searches, including Ashby. The index failure is not an employer
feed failure and is not permission to switch routes in production.

## Which replacements could deliver now?

The three Hightouch records within the 72-hour last-publication window were
Account Executive (Sydney), Deal Desk Manager (EMEA), and Director, Commercial
Legal. None is a software engineering match. Apollo.io and TrueLayer had no
records in that window even by last publication. All three boards therefore had
zero verified deliverable jobs in this snapshot. Replacing a broken route and
improving what reaches the Sheet are separate goals; do not spend extra
verification on these three off-brief roles.

The pinned selection code checks elapsed age against `posted_at` after a
provider-level hold. The final selected-candidate check rereads current
evidence, but the frozen-row publisher's provider hold only sees
`Job Platform`. A new exact board hold must follow immutable provenance across
both selection and the final append/retry; neither a platform name nor an
unbound employer label certifies a particular board. Continue to permit
reconciliation of an already-proven append without sending a second write.

For an isolated test, make the newly seen exact Ashby route return a plausible
republished software posting and verify it cannot publish on last-publish time
alone. Exercise official first-publication proof for the same stable posting
ID, stale proof, a different board with the same employer hint, an independent
existing Ashby delivery, a previously prepared generation, and a lost reply.
Compare raw inventory, held records, and exact new destination rows separately.
Keep all existing boards, journals, history and live schedules unchanged.
