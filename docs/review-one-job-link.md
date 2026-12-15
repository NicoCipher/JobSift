# Review one Instacart job link

This private operator command checks the official Instacart posting and its
matching Greenhouse application. It returns a link for review, not an approved
job. It does not write a file, job, database, Sheet, or delivery history.

A trusted reviewer confirms the previously reviewed Instacart employer
host, literal careers path, Greenhouse board and named application host.
Independently verify fresh public IPv4 addresses for those exact authorities.
Approve the exact private employer policy bytes through an independent
channel and provide its SHA-256. A job submitter does not supply that pin.
The approval must expire within 30 minutes, and the same approved policy can
cover new numeric job IDs while it is current.

The exact private employer policy uses the fields in the
[employer review setup](../validation/reviewed_greenhouse_manifest_v1/AUTOMATIC_REVIEW.md):
`greenhouse-employer-automatic-review-v1` schema; employer
`www.instacart.careers` and `/job`; Greenhouse board
`instacart` and application host `job-boards.greenhouse.io`;
`owner_ip` and `application_ip`; aware `approved_at` and `expires_at`.
Keep the file and approval channel private. The tool does not look up or
approve network addresses for itself.

From a trusted owner-run session with JobSift installed:

    job-scout review-link --review-only --job-id NUMERIC_JOB_ID \
      --approved-policy PRIVATE_APPROVAL.json --approved-sha256 APPROVED_PIN

The checked employer page must show the same job ID and official board before
the command checks the exact Greenhouse application. There are at most two
GET attempts, no redirects or retries, and no new schedule. The two-page
checker has a 10-second asynchronous deadline and a 2 MiB accepted HTML body
limit per page. A missing, changed, blocked or expired route returns a hold.

The result goes only to the caller's terminal. Do not send it to a public log.
Keep the original job identity intact and use the existing downstream reviews
for original posting date, work location, mandatory attendance and duplicates.
This command does not enable review for other companies, publish links, or
grant automatic access to an operator's private review session.
