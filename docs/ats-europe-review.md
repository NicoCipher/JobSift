# European ATS review: Personio, Teamtailor, Recruitee

These validation modules do not register a production collector, authorize delivery, change a
schedule, or write to a database. A posting's listing date and a vacancy's first publication
are separate facts. Unknown vacancy age fails closed, including apparent recent matches.

| ATS | Review capability | What prevents production activation |
| --- | --- | --- |
| Personio | Reused #237's bounded exact-board XML review and matched job page metadata. An in-window date remains ad-level evidence only. The previous saved run reported 68 leads and zero verified original vacancy dates. | The public open positions XML has `createdAt`, not a guaranteed original vacancy publication timestamp. Personio supports copying jobs as new drafts; a matching `datePosted` and new ID cannot disprove that origin. |
| Teamtailor | Reused #238's exact employer RSS parser. A same GUID, same position ID, or exact content copy is held; ad dates have no delivery authority. The previous saved run reported 107 dated listings across two boards and zero verified within 72 hours. | Vendor explicitly recommends copying an archived job as a new posting to reopen it. An exact content fingerprint only catches unchanged copies and timestamps do not establish lineage. |
| Recruitee | Added a pure parser for a saved, tenant-scoped XML response using the vendor's documented XML shape. Same references or listing URLs in scoped history are held; `posted` is recorded only as feed-added time. | Vendor says publication date changes on republish, and the XML spec's `posted` means entry into a feed. Tenant XML access is documented separately from the job-board XML format; no saved live endpoint/schema pair was verified here, and no original vacancy history was found. |

## Official sources

- Personio [Retrieve open positions XML](https://developer.personio.de/v1.0/reference/get_xml)
  and [Create a job / Copy an existing job](https://support.personio.de/hc/en-us/articles/115003421629-Create-a-job).
- Teamtailor [RSS guide](https://support.teamtailor.com/en/articles/11171756-rss-feed-how-to-guide)
  and [free-channel copy guidance](https://support.teamtailor.com/en/articles/5402774-overview-of-the-always-included-job-boards).
- Recruitee [tenant feed FAQ](https://support.recruitee.com/en/articles/8213076-faq-api),
  [XML job-board feed schema](https://docs.recruitee.com/docs/feed),
  [republishing date behavior](https://support.recruitee.com/en/articles/5006537-schedule-your-jobs-to-be-published-and-closed-automatically)
  and [Careers Site API authentication](https://docs.recruitee.com/reference/authentication-1).
  The vendor currently lists February 10, 2027 as the date its Careers Sites JSON API begins
  requiring a token. The XML offer feed is outside that token rollout; this is not evidence of
  a usable vacancy age field.

## What would unlock delivery

A pinned sample from an authorized employer or vendor test tenant must prove original publication
and stable parent-vacancy identity across a new post, edit, reopen, and changed-ID copy. Validate
that the published listing is still open, direct, fully remote, regionally eligible, and matched
under existing rules. Then test historical duplicate suppression through JobSift's normal
delivery journal in a disposable destination. New IDs, page markup, and first-seen time are not
substitutes. The added Recruitee tests use synthetic rows shaped like the vendor's examples;
none represents a verified live employer.

If an employer opts in, there are testable non-public avenues:
[Personio Recruiting v2](https://developer.personio.de/reference/get_v2-recruiting-jobs) requires
a recruiting read scope; [Teamtailor's token-authenticated API](https://docs.teamtailor.com/)
documents a requisition relationship when the employer enables it; and Recruitee offers
[publication events](https://docs.recruitee.com/docs/webhooks) plus
[restricted audit logs](https://docs.recruitee.com/docs/audit-logs). These are not public
discovery routes. None establishes complete historic lineage by itself: observing an event
after subscription does not show that the vacancy was never published before.

### Recruitee scoped calendar publication proof (default off)

An isolated public SkyCell listing and its exact `/c/new` form were read on
December 24, 2026. Their public hydrated offer state, published page and
integration identifiers agreed: company ID 131599, internal offer ID 2141270,
external offer ID 2886556, offer GUID h24le and details page ID 397422. The
structured ad date was December 21 (day only); applicant countries were
Poland, Spain and Romania. An exact same-offer candidate form exposed name,
email, labeled keyboard-focusable CV upload and submit controls. No
application was submitted. At observation its earliest possible civil-day
instant was outside 72 hours, so this actual example is **held**, not a
verified or delivered vacancy.

The explicit Recruitee proof route uses only the same employer's bounded
public exact listing and documented same-offer form, not a full-board or
feed refresh. It binds all observed numeric IDs and GUID, exact offer slug,
structured applicant scope, visible form controls and evidence hashes. The
calendar date uses UTC+14 start through UTC-12 end; an explicitly published
and open same-offer form constrains the upper bound only to a trusted
post-response observation time. A run-start clock alone does not justify
clipping the interval; such callers require the entire possible day. The
explicit scoped entrypoint can accept a post-response clock and advances the
shared batch evaluation time to that bound.
The normal source-discovery entrypoint accepts Recruitee as an exact board
scope of the existing shared publication preparation grant. One active
registered managed Review profile and expiring shared request budget may
include Teamtailor, Pinpoint, Gem (US only), and Recruitee. No separate grant,
storage or source Sheet gateway is created. Selected proof keys advance
the source cursor only after an immutable prepared batch is committed;
unselected or capped leads stay pending. Production callers use the real
post-form response clock; fixed run-start-only callers must prove the entire
civil-day interval. Separate managed release rechecks the exact profile,
brief revision, destination, history and proof expiration. Mixed synthetic
US and EU tests exercise one durable batch, shared cap and lost append
reconciliation without real Sheet writes.

Both bounds must be credible and the earliest must be within 72 hours at
selection and immediately before delivery. The shared request carries a
typed interval; `Job.posted_at` and exact age remain null. The existing
receipt/journal, strict matcher and known exact ID/content-copy/history
guards still apply. Form visibility is not a successful submission.

The public offer IDs do not establish unseen cross-ID parent-vacancy lineage.
No activation policy, schedule, real employer enrollment, storage schema,
or production destination is changed by this evidence capability. Current
positive route and receipt tests use synthetic dates and sanitized observed
field shapes. The raw XML endpoint remains unverified, and a known changed
or closed identity or copy remains held until independent authoritative
event/lineage evidence is available.
