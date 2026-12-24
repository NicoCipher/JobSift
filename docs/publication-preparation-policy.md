# Optional scoped publication preparation

The ordinary source-discovery CLI and workflows remain unchanged by default.
Only a trusted local operator may supply both
`--publication-preparation-policy <private-file>` and
`--publication-preparation-sha256 <exact SHA-256>`, alongside explicit
Headcount and private Review registration controls. Do not accept policies from
users, external feeds, or public workflow inputs. The digest binds exact bytes;
it is not a signature or substitute for trusted operator issuance. No real
policy, credentials, or scope are included here.

The bounded JSON policy requires version `publication-preparation-v1`, a new
canonical UUIDv4 `grant_id`, client/profile/destination IDs, current managed
brief and destination SHA-256 values, explicit provider/board lists, timezone-aware
expiry (within six hours), and a 2–15 request allowance. The existing provider
and profile guards must match before reservation. The global Headcount and
direct-request ceilings remain independently active.

The exact grant reserves its entire scoped employer allowance once, before any
HTTP, in the existing source-discovery cursor table under the immutable
`publication-grant-v1` namespace. This adds one compact row and a committed
transaction per authorized attempt, not a new table. Local SQLite must be the
same authoritative file; hosted operation requires the same authoritative
PostgreSQL database. No replicated SQLite claim is accepted. A failed or
ambiguous commit is never retried as permission to send. An existing marker
always holds, regardless of its contents or a changed digest/profile. Ordinary
discovery and private-review pruning/reset cannot remove these markers.
Markers currently remain indefinitely; future retention requires its own
approved design. Do not use an earlier database restore to replay a grant:
wait for expiry and issue a new policy only after authorized reconciliation.

The allowance limits scoped publication requests across providers, not the
separate existing general discovery budget. No automatic retry, refund, or
new grant is issued. Existing eligible pending-batch/recovery checks remain
authoritative. The existing independent finalizer must still be separately
authorized to release the prepared batch; a preparation grant never releases
or changes Google Sheets. No workflow dispatch, scheduler or production switch
is added by this CLI code.
