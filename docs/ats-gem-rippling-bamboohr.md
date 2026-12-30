# Gem ATS, Rippling and BambooHR source readiness

Scope: isolated provider review, no live sourcing or delivery. Gem ATS is not
Gemini. The validation code is not a registered collector, source preset,
scheduler job, or delivery entry point.

| Provider | Evidence-supported outcome | Gate before live automation |
| --- | --- | --- |
| Gem ATS | **Offline review works.** The [public Job Board API](https://api.gem.com/job_board/v0/reference) supplies exact board/post links and a per-post first-publication date. The [setup guide](https://help.gem.com/databases/gem-help-center/the-job-board-api) describes the list as currently open job posts, not full vacancy history. The [export schema](https://help.gem.com/external/gem-ats-data-export-schema) distinguishes jobs, openings and job posts with their own dates. | Confirm permitted use and verified employer board ownership. Require official employer evidence of original parent-vacancy age and stable identities through reopen/new post IDs, and durable earliest-date/delivery history; only then test isolated policy admission and recovery. Unknown age stays out. |
| Rippling | **No supported anonymous freshness collector verified.** The [requisitions guide](https://developer.rippling.com/documentation/rest-api/guides/job-requisitions) requires a token and the API SKU, and distinguishes requisition creation from public publishing. The documented [JobPost record](https://developer.rippling.com/documentation/rest-api/reference/schemas/jobpost) distinguishes publication status, record timestamps, and the parent requisition. Neither record creation nor update time attests to the first public vacancy date. | Obtain a vendor-approved public listing/detail contract or authorized employer feed with original vacancy date, stable parent/alias IDs, open direct apply link, and remote and country evidence. Do not use internal app routes as APIs. See [Rippling's developer guidelines](https://developer.rippling.com/documentation/rippling-platform/developer-program/guidelines) on approved access. |
| BambooHR | **No supported anonymous freshness collector verified.** The documented [Job Summaries API](https://documentation.bamboohr.com/reference/get-job-summaries) is scoped to callers with ATS settings access. Filtering by Open or sorting by creation does not prove first publication. [Hiring help](https://help.bamboohr.com/s/article/2099129) describes external partner feeds and possible lag, not a public first-publication API. [Developer terms](https://www.bamboohr.com/legal/developer-terms-of-service) prohibit scraping without prior written consent. | Obtain a permitted direct employer feed or provider-approved endpoint and stable, first-publication/reopen evidence. Do not automate newsletter/partner infrastructure, scrape an undocumented route, or substitute a cached board timestamp. |

## Offline Gem replay

```sh
python -m validation.gem_job_board_v1.replay /path/to/gem-archive.json --details 8
```

Supply an archived JSON object with `board` (official vanity slug), `as_of`
(timezone-qualified capture timestamp), `list` (array of original public list
rows), and `details` (object keyed by post ID containing separately saved
official detail responses). Optional `earliest_observations` records have
`internal_job_id`, `requisition_id`, and `first_published_at`. History can only
show that a vacancy may be older, never prove it was first opened recently.
Keep only the job-board metadata and descriptions necessary for review, not
credentials, application forms, or applicant data.

The runner uses no sockets or database, not even for missing details. It
inspects at most eight details per board, keeps descriptions out of its report,
and always produces zero delivery candidates. Exit 0 means the bounded archive
review was complete; exit 1 means partial/unavailable, and exit 2 means an
invalid archive. A successful archive replay is not a statement that a vacancy
is currently open or currently deliverable. The retained Fetch test metadata
comes from the saved #241 public review; descriptions are stubs and HTTP
list/detail interactions are simulated. Explicit US remote labels are tested;
the replay does not certify European or worldwide eligibility.

### Vacancy chronology across captures

```sh
python -m validation.gem_job_board_v1.chronology first.json second.json --details 8
```

Supply strictly increasing captures for one approved Gem board. The same provider
adapter verifies paired list/detail rows on every capture. Older verified aliases
can deprioritize a recent-looking repost before its detail read; changing a post's
timestamp or rebinding any of the three source IDs across captures leaves the
affected vacancy on hold. History reconstructed from paired responses can only
show that a vacancy is known to be older (or that the provider data conflicts).
It cannot prove a parent vacancy's first public opening. The output remains review
only, with no delivery candidates. A partial archive never proves that an omitted
post closed or that an unknown parent is new. Keep the source captures in an
authorized private evidence store; the chronology does not authenticate archives.

