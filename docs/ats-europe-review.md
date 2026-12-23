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
