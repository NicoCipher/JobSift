# Where checks and jobs went on December 12–14, 2026

Baseline for review is 75b7e639. These are earlier archived runs, not a trial of that commit. All four persisted partial collections.

| Run (UTC) | Attempted | Success | Partial | Failed | Last completion over 72h ago | Raw | Unique normalized | At most 24h old | Inventory memberships |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| [176](https://github.com/NicoCipher/JobSift/actions/runs/48969056549) Dec 12 | 387 | 304 | 12 | 71 | 21 | 53035 | 6683 | 1605 | 2073 |
| [177](https://github.com/NicoCipher/JobSift/actions/runs/49017675652) Dec 12 | 363 | 295 | 0 | 68 | 0 | 16176 | 3584 | 114 | 254 |
| [178](https://github.com/NicoCipher/JobSift/actions/runs/49115637251) Dec 13 | 387 | 317 | 3 | 67 | 249 | 17864 | 3846 | 9 | 205 |
| [179](https://github.com/NicoCipher/JobSift/actions/runs/49213726439) Dec 14 | 388 | 319 | 2 | 67 | 279 | 21129 | 6694 | 15 | 207 |

Read report.json fan_in.metrics and coverage.json observed.targets from artifacts 16615130867, 16635411738, 16677250882 and 16718805505. Count only known revisit_hours above 72. Intersect target_identity sets where status equals invalid_target. The **same 62** failed in every run, accounting for 248 of 1525 attempts. Across all attempts there were 257 invalid targets, 13 rate limits and 3 forbidden responses. Recheck repeated failures less often with bounded recovery probes and compare overdue productive boards at fixed cost. The 248 checks are an upper bound on historical capacity, not available new jobs.

[Discovery 197](https://github.com/NicoCipher/JobSift/actions/runs/49229738079) artifact 16725034089 confirms 300 expiry checks, 299 active, one valid empty and zero admissions. Protect productive boards when testing first checks.

## Delivery evidence

[177 delivery log](https://github.com/NicoCipher/JobSift/actions/runs/49017675652/job/150772123430) evaluated 7373 retained postings. Among 1598 aged at most 24 hours, 31 passed title, 23 passed market, 7 passed remote and 7 were confirmed. The older two 24-hour bands contributed 10 each. History suppressed 27 groups. Zero selected despite a delivered batch status. The daily counter of 12 cannot establish additions from this batch. No evidence proves a false suppression. Retained postings span runs so dividing these matches by the current check count would misstate yield.

[178 review](repeated-invalid-source-review-2026-12-13.md) records one retained release. Exact new unique Sheet additions by region remain unknown across these archives. Other job logs were incomplete in the available listing.

## Official job sample

[Employer evidence and original postings](../validation/verified_greenhouse_intake_v1/README.md) identify six Greenhouse witnesses. All five board coordinates were absent from the 179 attempted list and 197 health evidence, consistent with the earlier parent registry review. The plan ZIP returned 404 on recheck. Absence applies to these routes only.

| Board | Posting | First published | First observed gap | Independent decision on Dec 14 |
| --- | --- | --- | --- | --- |
| turnkeycareers | 4465190009 | Oct 23 | Board absent | Stale despite update |
| keebo | 5470466008 | Nov 10 | Board absent | Stale |
| caylent | 5973732004 | Apr 20 | Board absent | Stale |
| coalition | 4762239005 | Dec 10 | Board absent | Stale |
| datagrail | 8220120003 | Dec 2 | Board absent | Stale |
| datagrail | 8204094003 | Nov 16 | Board absent | Stale |

Zero confirmed eligible misses among these six. No per-job evidence assigns a fresh miss to an unchecked admitted board, failed fetch, wrongful rejection or delivery block. For example, the [Hightouch and Apollo route failures](repeated-invalid-source-review-2026-12-13.md) establish missing feeds, but their 109 listed IDs still need original dates, eligibility and delivery history.

## Replay a small substitution without writing to JobSift

Run `python scripts/replay_board_swaps.py inputs.json 176/report.json 177/report.json 178/report.json 179/report.json` with extracted original reports in time order. The last report provides the planned identities and time. Score the decisions against its outcomes only after selection.

Supply three private arrays in inputs.json. Use `verified` for ordered, independently checked Greenhouse identities, `known` for already covered routes and `protected` for productive identities. Use the full registry and yield history for any prospective test. The script trusts those lists and cannot establish independent verification, complete history or admission. It makes no network requests and never updates a scheduler, registry or job.

Require continuous empty invalid observations in all supplied prior runs over at most seven days. Keep every productive, partial, throttled or ambiguous route. Allocate at most a tenth of repeated failures, capped at six Greenhouse listing requests. Keep two of those slots for individual job checks. No retries or pagination in this model. Due time stays 24 hours after the last real check. Do not extend it when skipping a board.

For the December sample the four roots in order were greenhouse:coinbase, greenhouse:airbnb, greenhouse:elastic and greenhouse:okta. Exclude every route in the available #181 parent registry and protect every board returning postings in #176–178. This later registry screens candidate novelty only. The exact #179 parent and longer-term productivity history were unavailable.

Of 388 checks, keep 382 and defer six Greenhouse routes (overstory, kunai, janeasystems, coverahealth, hightouch and gr8tech). All six actually returned invalid with zero postings in #179. Their next deadlines fall around 13:31 UTC on Dec 14. This is an offline budget model. The replacement observations were made two days later and cannot establish what would have been available in #179.

## Prefer a previously productive board missing from the selected checks

Optionally supply `prior_links` from a single client's earlier remote software deliveries. Use only the active parent registry for `known` in this mode. The caller must check the source, dates and completeness of these private inputs. All represented registry boards are protected from deferral. Reserve at most one listing slot for an active board with two or more distinct prior Greenhouse posting IDs and no attempt in the supplied history or planned board list. Rank by distinct IDs, breaking ties by exact route. Remaining slots still accept reviewed new roots. This is an offline alternative to the first allocation, never an additional budget.

With US tab revision 40 predating #176, the available #181 registry, no extra roots and one detail slot, the top route was greenhouse:affirm with three historical IDs. The earlier #179 parent registry was unavailable. This is a retrospective test of ranking, not evidence of historical admission. Two deferred routes returned zero postings on #179, while 386 planned checks were preserved. The current-day application review is separate because the posting appeared after the replay window.
