# Ashby original date: bounded offline proof

[Ashby's public job posting API](https://developers.ashbyhq.com/docs/public-job-posting-api)
documents `publishedAt` as the most recent publication. On JobSift main
`133753929f415e532823715ded6a6c5b49910e81`, the Ashby collector maps that field
to `Job.posted_at`. Both daily-batch selection and freshness before append
read that field. The public timestamp can therefore look fresh after a
republish. This is a code/evidence gap, not proof of a bad production row.

## Narrow archive check

Reviewed the saved result artifacts and persist/delivery summaries for
[#176](https://github.com/NicoCipher/JobSift/actions/runs/48969056549),
[#178](https://github.com/NicoCipher/JobSift/actions/runs/49115637251), and
[#179](https://github.com/NicoCipher/JobSift/actions/runs/49213726439). #176
selected zero. #178 and #179 each selected one; the previously verified
delivered links for those exact runs were Greenhouse. Discovery pilot #198
does not publish jobs. No verified Ashby repost passing strict age was
found in this scope. The summaries contain aggregate provider counts and
age buckets, not exact original timestamps or row-to-history joins. These
observations cannot clear other runs or show how often the mismatch occurs.
No provider request, live database read, or Sheet read was needed.

## Rehearsal, no runtime caller

`pytest -q tests/test_ashby_original_freshness_proof.py` uses the actual
collector, local temporary SQLite, actual selection/finalization, and a fake
Sheet. The transport is mocked; no request goes to Ashby. It proves that
the unmodified path can append a synthetic last-publication false positive,
including when the job identity was already seen. It then locally injects
a **test-only** evidence guard at selection and immediately before append,
scoped to the two replacement-board identities discussed in #150:
`ashby:apollo` and `ashby:hightouch-inc`. `ashby:apollo-graphql` is outside
scope; there is no production toggle, broad source pause, or change to #150.

- A never-seen repost or one seen only recently is not proof of original age.
- An exact observation more than 72 hours ago proves the original is too
  old, even if the board's publication timestamp is now recent.
- An independently verified original date must bind to the exact board,
  posting ID and canonical URL; a wrong URL or conflicting observation does
  not authorize a job. Valid exact original evidence remains distinguishable
  from an unknown date.
- If no append exists or an earlier attempt is unconfirmed, new writes are
  held. The exact after-image of a prior append may reconcile to delivered
  without writing a duplicate. This does not retroactively prove freshness.

Production would still need an approved, independently authenticated
original-date evidence source, exact data lineage beyond a disposable
fixture, and a separate deployment decision. This draft only documents and
tests a candidate seam. No collection, registry, schedule, production
policy, database, journal or Sheet changes are activated.
