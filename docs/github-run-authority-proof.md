# Hosted server-created slot authority (isolated proof)

## What is proved and what remains held

The approved policy is one global immutable grant per verified **server-created**
slot. GitHub may delay a scheduled event; the creation timestamp is not evidence
of its originally intended cron occurrence. Missing slots are skipped, never
backfilled, and no scheduler, cap, permissions, credentials, source settings,
or production state changes in this proof.

The existing public GitHub endpoint
[Get a workflow run](https://docs.github.com/en/rest/actions/workflow-runs#get-a-workflow-run)
supports public unauthenticated access. The intended read is one fixed-host GET
for this repository's own exact run ID. The isolated validator accepts only
an injected HTTPX MockTransport; an ordinary hosted invocation has no client
and remains held. No GitHub call or source request was made in these tests.

The validator requires canonical existing repo ID 1356268330, self repository
and head repository, owner ID/name corroboration, exact schedule event, main
ref, attempt 1, SHA, workflow path/name and an independently pinned numeric
workflow ID. The latter has not been obtained from existing evidence, so
synthetic test fixtures use a clearly fake ID. The response cannot pin its own
workflow ID. An eventual hosted adapter needs separately established exact
workflow identity and trusted runner context; neither an arbitrary CLI
argument nor public metadata alone authorizes a source request.

For first-attempt in-progress runs, the server's created and started timestamps
must be in the same existing 00:43 / 08:43 / 16:43 UTC slot as the trusted
observation clock, all before slot + 30 minutes, with created <= started <=
pre-request clock <= response-completed clock. A delayed run created in an
earlier slot or started after the 30-minute boundary is held. Post-response
clock crossing a boundary, regression, unknown/naive time, or contradictory
identity also holds.

The returned deterministic scope ID matches the existing global slot UUID
algorithm and recurring publication grant identity; a second run in the same
slot cannot create a distinct grant through this evidence. The existing
atomic grant reservation must still enforce one-use admission at integration.

The helper refuses token/cookie/proxy/env routing/redirects/hooks/client query
parameters, validates the response URL and media type, bounds JSON to 64 KiB,
and rejects duplicate keys and ambiguous payload/HTTP errors. Failures are
redacted and never retried. The proof does not add a workflow permission
or activate anything. Existing guard-off behavior is unchanged.
