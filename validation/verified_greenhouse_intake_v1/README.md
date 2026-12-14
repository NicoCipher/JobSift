# Five employer-verified Greenhouse intake leads

The September open-jobs CC0 board catalog, pinned at GitHub blob
`52119d874df1b92fb11a71aadeba27fba19c00ef`, supplied leads only. Each
coordinate below was checked separately on the employer’s careers surface
and the actual unauthenticated Greenhouse Job Board API on Dec 14, 2026 UTC.
A reachable board is not permission to activate it or proof of a fresh job.

| Exact board | Employer evidence | Public feed rows | Witness / original date |
| --- | --- | ---: | --- |
| `greenhouse:turnkeycareers` | [Careers redirects to Greenhouse](https://www.turnkey.com/careers) | 5 | [4465190009](https://job-boards.greenhouse.io/turnkeycareers/jobs/4465190009), Oct 23 despite Dec 14 update; US or Canada in the detail |
| `greenhouse:keebo` | [Careers embeds its Greenhouse board](https://keebo.ai/careers/) | 3 | [5470466008](https://job-boards.greenhouse.io/keebo/jobs/5470466008), Nov 10; explicitly remote US |
| `greenhouse:caylent` | [Careers links the board](https://caylent.com/careers) | 46 | [5973732004](https://job-boards.greenhouse.io/caylent/jobs/5973732004), Apr 20; US engineering, up to 50% travel |
| `greenhouse:coalition` | [Employer openings](https://www.coalitioninc.com/jobs); Greenhouse links redirect to the employer | 34 | [4762239005](https://job-boards.greenhouse.io/coalition/jobs/4762239005), Dec 10 UTC; US variant, employer detail loaded via redirect with an Apply link but form completion was not tested |
| `greenhouse:datagrail` | [Careers links the exact postings](https://www.datagrail.io/careers/) | 5 | [8220120003](https://job-boards.greenhouse.io/datagrail/jobs/8220120003), Dec 2, and [8204094003](https://job-boards.greenhouse.io/datagrail/jobs/8204094003), Nov 16; explicitly remote US |

Counts are from one HTTP 200 public list response per named board, not
verified job matches or a freshness sweep. Greenhouse documents
[`first_published` and updates separately](https://docs.greenhouse.io/job-board.html).
None of the witness roles passes an original 72-hour check. The old
`ashby:turnkey` catalog entry is not the employer-endorsed route and is not
part of intake. Ashby's public `publishedAt` would only show last publication.

## Exact absence evidence

All five coordinates and the Turnkey Ashby alternate were absent from:

- Checked-in 2,044-target registry at
  `f2fad5bbb764edf79b4a3646b4fda7d81ad429a0`.
- [Discovery #197](https://github.com/NicoCipher/JobSift/actions/runs/49229738079)
  artifact 16725034089, `report.json` → `runtime_overlay.health_evidence`:
  897 identities at 06:46:59 UTC. ZIP SHA-256:
  `62dcb602b973bf39a11cde54f236562cb738576dbbee1fcf630a71ec722beda8`.
- [Inventory #179](https://github.com/NicoCipher/JobSift/actions/runs/49213726439)
  plan artifact 16718120950: 598 dynamic admission evidence entries, 2,642
  parent targets, and 388 scheduled targets. ZIP SHA-256:
  `9ffbb3afedd74be7b64e4a73f727178a28ee84acc0277ec20ea008bf48a3b1fa`.

The archives do not prove present-day database state, absence from the
unpublished candidate queue, or absence of every possible employer alias.

## Rehearse without network or production writes

Run `pytest -q tests/test_offline_greenhouse_intake.py`. The public
coordinate paths are fixtures only. JobSift's existing parser starts from
an exact ATS posting path, not a bare landing page or Coalition's custom
absolute application URL. The real intake store, public-feed probe,
48-hour admitted snapshot, runtime overlay, Greenhouse collector, matcher,
72-hour batch policy and delivery journal are invoked against synthetic
HTTP responses, temporary SQLite and an in-memory Sheet stand-in. Old
real posting timestamps and a fabricated unknown-date control are
withheld; one explicitly dated synthetic positive is written only to the
stand-in, once, even after a lost reply and retry. This rehearsal does not
alter runtime or prove a live admission, capacity or client result.
