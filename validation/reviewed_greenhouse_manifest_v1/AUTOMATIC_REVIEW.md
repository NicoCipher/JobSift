# Check one employer link for review

This command checks one independently approved employer posting and one
exact Greenhouse application on the global Greenhouse host. It does not
approve a job, check duplicates, collect inventory, write data, or publish.

## Approve one employer, then check numeric job IDs

A trusted reviewer confirms a single employer host and exact posting path
(for example /job), its official global Greenhouse board and application
host, and the public IPv4 addresses of the two authorities. Use a short-lived
independent approval. The private JSON has these fields:

- schema: greenhouse-employer-automatic-review-v1.
- approved_at, expires_at: aware ISO 8601 timestamps, at most 48 hours apart.
  Use a short window where practical.
- employer_host, employer_path, owner_ip: exact authorized employer authority,
  literal posting path, and independently approved public IPv4.
- board, application_host, application_ip: exact official global Greenhouse
  board and named application authority, and its approved public IPv4.

    python -m validation.reviewed_greenhouse_manifest_v1.automatic \
      --review-only --approved-route PRIVATE_EMPLOYER_APPROVAL.json \
      --approved-sha256 APPROVED_PIN --job-id NUMERIC_ID

Use the same independently approved employer file for other numeric IDs on
that board while it is still current. The command accepts digits only in
this mode. The approved hosts and paths determine the two requests; the
ID supplies only the two query values. The employer page must contain one
visible official Greenhouse iframe proving the same board and ID before
the exact clean form is checked. It does not learn employers, paths or
boards from arbitrary links. A missing, changed, ambiguous or blocked
answer means hold, not a retry.

## Optional: approve one exact posting instead

For the older per-posting path, a reviewer confirms the exact employer page,
the prior observed Greenhouse iframe and the board/posting ID, then separately
confirms the public IPv4 addresses for both named HTTPS endpoints. The
private JSON has these fields:

- schema: greenhouse-automatic-review-v1.
- approved_at, expires_at: aware ISO 8601 timestamps. Authority lasts at most
  48 hours. Use a shorter window where practical.
- employer_host, owner_url, owner_ip: exact authorized employer host, full
  posting URL with one gh_jid, and independently approved public IPv4.
- board, job_id, observed_iframe: exact Greenhouse board, numeric posting ID,
  and prior observed iframe src. The checker must see that same src again.
- application_url, application_ip: exact approved global Greenhouse form URL
  with only for and token in that order, and its approved public IPv4.

Run from the repository checkout with its Python dependencies installed:

    python -m validation.reviewed_greenhouse_manifest_v1.automatic \
      --review-only --approved-route PRIVATE_APPROVAL.json --approved-sha256 APPROVED_PIN \
      --submitted-url 'EXACT_EMPLOYER_POSTING_URL'

Use an independently delivered pin for the exact approval bytes. A submitted
URL is only compared for equality; it never chooses an endpoint or board.
The checker performs no more than one GET per endpoint, with no DNS lookup,
redirects, retries, shared cookies, credentials, or proxies. The total network
window is at most 10 seconds (4-second per-I/O limit), with up to 2 MiB of
plain HTML per response. It checks full framing and a recognized submit
control in the exact application page; client-rendered forms may be held.

Success prints a review candidate with the exact Greenhouse apply_url,
provider key, and capture hashes. No bodies are printed or saved. A recognized
form is not eligibility proof. Independently verify active status where
needed, original date, location, work-from-home and attendance requirements,
and duplicates using the existing review rules. Keep the original job
canonical identity unchanged. Do not wire this into collection or delivery.

The repository does not contain a live approved route for this command.
Before an operator uses it against a real posting, they need approved exact
employer ownership and address evidence, an independent approval channel, and
a specific review-only run authorization. Fixtures make no live requests.
