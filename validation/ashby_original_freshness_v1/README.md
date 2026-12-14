# Ashby original date: offline integration regression

[Ashby's public job posting API](https://developers.ashbyhq.com/docs/public-job-posting-api)
documents `publishedAt` as the most recent publication. The Ashby collector
maps it to `Job.posted_at`. A recent value and an unchanged posting identity
therefore cannot establish that a job was originally published recently.
A recent first observation is also not an original timestamp.

## What was observed

An earlier narrow archive check reviewed runs
[#176](https://github.com/NicoCipher/JobSift/actions/runs/48969056549),
[#178](https://github.com/NicoCipher/JobSift/actions/runs/49115637251), and
[#179](https://github.com/NicoCipher/JobSift/actions/runs/49213726439). #176
selected nothing; #178 and #179 each selected one, and the verified
deliveries for those runs were Greenhouse. The archives did not contain
the row-level original dates or history joins needed to identify an Ashby
false positive. This does not clear other runs. Discovery pilot #198 did
not publish jobs. No new production information is used here.

## What the test proves

`pytest -q tests/test_ashby_original_freshness_proof.py` uses a mocked
Ashby response, the real collector, disposable SQLite, the original-date
gate introduced in #167, and a fake Sheet. It exercises a new job and a
retained posting with an unchanged identity, each with a recent public
publication date. Both stay unproved without independent original evidence.
An exact independently verified employer record can pass at 72 hours, an
older record or wrong identity cannot, and a lost reply is reconciled
without appending the accepted job again.

There is no shadow proof helper or source-specific production change in
this regression. The independent records are synthetic and do not
authenticate any Ashby job or authorize an integration. Nothing changes
collection, the registry, delivery settings, or the live path.
