# Workable, Pinpoint and Breezy HR — evidence-only integration

This patch does not wire a new source, change publishing permissions,
or change a schedule. Public collection, accepted vacancy proof and
confirmed new delivery are separate outcomes.

| Provider | What the code supports | What remains unproven |
| --- | --- | --- |
| Workable | Reuses #224's bounded transient-recovery patch. A single 502/504 detail retry per board uses only a spare request; all first attempts retain priority. Partial HTTP replies cannot confirm coverage; a failed reply with Retry-After stops detail calls. Existing canary and publisher gates remain unchanged. | Workable documents that republishing can refresh the career-page date. Even matching creation and publication for a new shortcode cannot prove the parent vacancy is new. #200 can recognize exact replays against a known frozen receipt, but does not automatically restore durable alias history after a thin update. |
| Pinpoint | Current-main review reader requires exact employer-hosted posting and apply routes and retains separate variant and parent requisition IDs. Partial responses and cooldown signals cannot establish candidate proof. | Pinpoint says reopened jobs are treated as new posts with updated opening dates. The public observation cannot supply original parent publication. |
| Breezy HR | Reuses the bounded collector from #142, separately from its draft dispatch, database and reservation changes. A fresh-looking public JSON listing is hydrated through its exact employer-hosted job page. The collector records a plausible structured job-page date as an observation, not first-publication proof. The office shown in the feed is not applicant eligibility; an explicit structured applicant country is required. | Lifecycle evidence for original vacancy publication across reactivation and copies, independently verified public visible-list membership (#197), and Workable/Breezy shared durable reservation are still required before activation. |

Breezy's #142 saved review reported **476** unique postings on four boards,
three observed posting dates within 72 hours and **zero** US software matches.
The public job-page date for one apparently recent feed row was in November
2024. These are reported historical observations, not new sourcing results.
The branch does not use the new ID, feed date, or latest opening date as
official first-published evidence.

Official documentation:
- [Workable: career-page dates can be refreshed by republishing](https://help.workable.com/hc/en-us/articles/7396971817623-Can-I-remove-the-Posted-X-days-ago-from-our-careers-page-jobs)
- [Pinpoint: reopening updates the opening date while retaining job data](https://help.pinpoint.support/en/articles/2613522-reopening-a-job)
- [Breezy HR: position lifecycle](https://help.breezy.hr/en/articles/5617327-changing-the-status-of-a-position)
- [Breezy HR: remote posts may list the head office; locations can be cloned](https://help.breezy.hr/en/articles/5297503-job-posting-guidelines)

The tests use mock HTTP and disposable local storage. The Breezy replay runs
the exact collector twice, uses the normal matcher and prepares a strict
delivery batch: neither the newly observed posting nor the stale reopened
posting is eligible without bound original-publication evidence. It does not
publish. No production PostgreSQL, Sheets or employer-hosted endpoints are
used in verification.
