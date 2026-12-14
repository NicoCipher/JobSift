# Reviewed Greenhouse intake v1 (default off)

This adds an explicit discovery option, not a production rollout. No checked-in
registry, production workflow or schedule turns it on. It neither creates
a second check lane nor writes a job, batch, delivery journal or Sheet row.
The existing host and health budget remain unchanged.

## Exact public provenance

The fixed manifest in `job_scout/reviewed_greenhouse_seeds.py` ties exactly
five reviewed employer career pages to their canonical Greenhouse board and
posting coordinates:

| Company | Board | ATS posting witness |
| --- | --- | --- |
| [Turnkey](https://www.turnkey.com/careers) | `turnkeycareers` | [4465190009](https://job-boards.greenhouse.io/turnkeycareers/jobs/4465190009) |
| [Keebo](https://keebo.ai/careers/) | `keebo` | [5470466008](https://job-boards.greenhouse.io/keebo/jobs/5470466008) |
| [Caylent](https://caylent.com/careers) | `caylent` | [5973732004](https://job-boards.greenhouse.io/caylent/jobs/5973732004) |
| [Coalition](https://www.coalitioninc.com/careers) | `coalition` | [4762239005](https://job-boards.greenhouse.io/coalition/jobs/4762239005) |
| [DataGrail](https://www.datagrail.io/careers/) | `datagrail` | [8220120003](https://job-boards.greenhouse.io/datagrail/jobs/8220120003) |

The CC0 open-jobs blob `52119d874df1b92fb11a71aadeba27fba19c00ef` provided
leads, not authority. Each employer/ATS pair and current public list was
checked independently on Dec 14, 2026. Turnkey's unendorsed Ashby lead is
excluded. No private Sheet or unpublished employer data is used. The
Coalition hosted posting redirects to the employer's custom URL; the supported
canonical intake input is the verified Greenhouse posting path. This does
not replace or add support for the separate bare-board intake path.

## Opt-in and invariants

The existing source-discovery `run` command accepts
`--include-reviewed-greenhouse-v1`. Without that explicit flag it does
nothing new. The only supported workflow entry for this pilot is a
first-attempt manual dispatch of `.github/workflows/live-source-discovery.yml`
in `NicoCipher/JobSift`, ref `main`, input `reviewed_greenhouse_v1=true`.
It defaults false. Only the explicit pilot also passes the existing
`--skip-discovery` option: no unrelated Common Crawl queries are started.
The scheduled and native inventory paths get neither pilot option. The
workflow refuses the pilot off main, on rerun, or once review evidence has expired (Dec 16, 2026, 17:00 UTC).

Obtain explicit approval to run that exact workflow and current reviewed
main commit once; approval to merge is not approval to dispatch. Verify
the `jobsift-live-source-discovery` group is idle first. It still has the
existing non-overlap protection and ordinary GitHub pending behavior:
a new queued run can replace the one pending run, so do not dispatch
against pending work. An API dispatch timeout or unknown reply is not
proof of no run. Record the original attempt, inspect GitHub run history
and the corresponding report artifact/step summary by run ID, and do not
dispatch again or rerun it if the result is pending, canceled, failed,
timed out, or cannot be attributed reliably. A runner rerun with the pilot
input is explicitly blocked. There is no self-dispatch or automatic retry;
a distinct dispatch would require new user approval.

Read the same run's `jobsift-source-discovery-<run ID>` artifact,
`report.json` → `reviewed_seed`. Compare the five expected exact identities,
newly queued count, static/already-known/alias holds, actual checked board
classifications, never-checked-in-this-pass identities, newly admitted
identities, and the final active overlay. These are distinct outcomes.
The pilot still performs one standard health pass and can recheck existing
boards. Urgent renewals may consume the entire cap; a report can show
only queued boards and no first probes. Neither board admission nor an
active post proves original job freshness, client eligibility, or delivery.
The tests do not run the option against production.

- A current review is required before inserting queue entries. V1 is fixed to
  the review at 17:00 UTC on Dec 14, 2026, and refuses seeding at or beyond
  48 hours after that evidence. A future rollout after expiry requires a new
  public review, not a timestamp bump or a new HTTP result standing in for
  employer ownership. Intake stores the fixed review timestamp rather than
  today's time. The employer URL and exact ATS posting are persisted as
  discovery provenance in the existing schema.
- Frozen registry matches are skipped. Already-known targets are skipped
  atomically without rewriting discovery provenance or health evidence;
  replay adds no duplicate targets/evidence. If a frozen or dynamic route
  differs only in case, retain its exact coordinate and hold the reviewed
  route rather than creating another probe. A future alias appearing after
  insertion still holds that first reviewed probe. A new queue entry has no
  health result, admission, reserved slot, or freshness permission.
- The normal expiry guard, ordering and total check cap remain responsible
  for deciding which boards to probe. The opt-in cannot raise 300 checks
  or the 48-hour admission-health window. A queued source may remain
  unprobed; a 404, restriction, rate limit, malformed response, or empty
  feed does not establish active health. A never-probed reviewed-only entry
  cannot be selected or begin its first logical probe at or beyond 48 hours
  after its fixed ownership review. If the deadline passes after selection,
  the run skips the late probe without a provider request or a replacement.
  This insert-only batch cannot refresh a held row. An independent regular
  discovery observation, or a first probe already completed while eligible,
  leaves later selection under normal health rules.
- Board health and a job's original 72-hour posting check are different.
  The public witness job may be old. A later check or update timestamp
  does not make it new, nor does an active feed prove any deliverable links.

Run `pytest -q tests/test_reviewed_greenhouse_seeds.py` for isolated tests.
They use temporary SQLite and mock HTTP, including the real run selector
with a cap of two, a guarded earlier existing renewal, a 404, an empty
board, and separately positive health that later expires. No live registry,
Google Sheet or delivery operation is called.
