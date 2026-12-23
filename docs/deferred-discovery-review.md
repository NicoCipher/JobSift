# Private unverified discovery evidence

Needs Review is a read-only part of the existing owner Review view. An Ashby
lead may lack an employer-verified original publication date or proof that
applications are open. Even when the index reports a recent remote opening,
this evidence does not qualify it for verified inventory, delivery, quota or a
Google Sheet. The panel has no release action.

## Default state

The normal release, batch and sourcing paths are unchanged. No production
discovery job receives a Review key or a writer. Neither the Review route nor
the panel takes deferred requests unless the separately gated read-only kind
is explicitly enabled on both the server and the existing Review workflow.
Do not enable the reader or authorize an automatic writer as part of this
code release. The existing source-discovery CLI accepts explicit
`--private-deferred-review-client` and `--private-deferred-review-profile`
flags only with explicit Headcount opt-in and the existing protected Review key.
It resolves the exact registered client before making external requests.
No default workflow passes these flags or gets the key; unattended activation
requires separate authorization to extend that workflow's secret scope.
The default US discovery brief does not authorize a client.


## Manual Workable exact observation

The existing verification CLI also accepts the explicitly selected
`review-workable-exact` command with one canonical approved Workable posting URL,
the existing database path, and an exact registered client and profile. It reads
the same existing protected Review key only when this command is explicitly
requested. There is no new workflow opt-in, canary expansion or scheduled run.

The exact employer detail must be bound to the approved account and shortcode,
public/published, with substantive employer content, strictly matched role and
remote country facts, and a recent aware employer-reported advertisement time.
Old, future, missing or conflicting dates stay out. A known closed or
disqualified exact posting withdraws only that Workable card. The read-only
projection may show its direct employer posting, not an unverified application
form. No original date or acceptance proof is claimed, no verified inventory or
delivery is created, and the command prints only a private-review status/count.

## Bounded same-table storage

An explicitly injected writer accepts a currently active, managed profile
with the same ready destination, sourcing plan, and exact current authorized
brief. A writer cannot send to a Sheet. Optional storage errors do not interrupt verified inventory, and private database or brief diagnostics are not printed. The separate namespace in
`source_discovery_cursors` uses one encrypted row per supplied profile,
with a 64 KiB read cap, up to 40 candidates, and bounded exact withdrawals.
It does not change existing provider cursor records or install schema.

Private reads recheck the current registered scope and recent catalog status.
Repeated observations do not extend a candidate's visible lifetime; the
client's age rule and six-hour evidence lifetime both apply. Known exact
adverse observations retract evidence; absence from a result page and a
different provider query chunk are not adverse observations. Expired links
are not shown even if maintenance has not run. An explicitly enabled scoped
writer can compact on a later run; expired encrypted identity-only holds
prevent stale replay and are deleted after their bound. Capacity-evicted candidates also retain a replay hold. If the row or hold set cannot fit its cap, the writer closes the private queue with a temporary empty hold, including on first write. Without an enabled
writer, no background deletion is promised. Database snapshots/backups are
not erased by row expiry.

The owner calls the existing Review read action with a separate evidence
kind. It uses the same server-only encrypted transport implementation with
a separate context and a short request/profile ticket. No evidence titles,
employers, URLs, or client names should appear in public logs, summaries or
artifacts. Existing prepared batch Release remains separate.
