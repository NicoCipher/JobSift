# Workable shadow integration

This draft adds a collector and bounded read-only harness for Flosum, Methods,
LawnStarter, and Moneyfarm. It is not enabled in scheduled
inventory. The read-only harness publishes nothing and opens no data store.

- The Workable-hosted widget exposure is the board input. The SPI endpoint in
  the [Workable help page](https://help.workable.com/hc/en-us/articles/115012771647-Using-the-Workable-API-to-create-a-careers-page)
  returned 401 on all four cohorts, so this proof used the public listing and
  public Workable-hosted job page detail JSON. No credentials or redirects.
- Use the stable shortcode and Workable-hosted application path. The widget
  repeats a shortcode across locations. Merge matching rows, fetch detail
  once, and quarantine contradictory original dates or identities.
- Leave timestamps unknown when the created day differs from the listed day,
  when detail does not corroborate the same UTC publication day, or when no
  detail is verified. A February-created role listed again in November is not
  a fresh November role. This still needs a controlled publication/repost
  lifecycle proof before automatic delivery.
- Explicit public/published detail, stable ID, and explicit workplace are
  required before positive freshness and remote evidence. Hidden locations
  cannot become eligibility evidence. A 429 stops further detail calls on this
  board. Partial collections cannot signal absence-based closure.
- At 19:16 UTC Dec 12, all four boards responded (433 raw rows including
  repeats). Five corroborated jobs were within 72h, all five were rejected by
  the existing US software-remote brief. No links went to any sheet.

Run `python -m validation.workable_provider_v1.run` for a bounded live
read-only retest, or `python -m pytest -q tests/test_workable.py` for offline
tests. Next: evaluate address/remote corroboration and date semantics against
the real application page, then test source admission, planner/fan-in and the
existing matcher and dedupe before any release. Breezy HR is next; do not lower
freshness or role constraints just to make a board appear productive.

## Release-candidate validation

The typed registry now recognizes only the four named Workable boards. The
existing active registry and workflows are unchanged, so none is selected
automatically yet. The actual inventory planner, refresh shard, manifest and
fan-in path were used with a disposable inventory. A simulated Sheet append
committed but its reply was lost: retry recovered the original row without a
second append. The next batch selected zero duplicates. A throttled board
could not authorize a closure. Workable gets one fairness slot per refresh
and does not participate in the existing yield bonus.

Do not opt into the main cohort until a bounded canary shows a new provider
timeout cannot stop existing sources and an eligible public application is
verified as accepting. Missing or uncertain publication evidence stays
ineligible. Never add an ATS board by silently replacing frozen health
evidence.

The exact public listing and application routes are board-qualified:
`https://apply.workable.com/<board>/j/<shortcode>[/apply]`. The generic
shortcode routes issue a redirect, so the candidate keeps the confirmed
same-board canonical endpoints directly. A 200 on the generic application
shell alone does not prove the provider is accepting applications.

The optional canary persistence function only accepts one validated Workable
artifact for one approved board. An incomplete provider response contributes
no records, receipt, or closures and never participates in primary fan-in.
It is not yet wired into the workflow. Keep a single publisher and preserve
the main cohort's completion criteria when adding that stage.

## Optional native stage

The single-board canary step is inactive unless
`JOBSIFT_WORKABLE_CANARY_ENABLED` is set to `true`. It runs only on the first
attempt of a scheduled native refresh, after the matching primary cohort
completes with full fan-in and before the existing publisher. It will not
activate from a manual or backup dispatch, attempt retry, or degraded primary
receipt. It has a 50-second total timeout and a bounded detail request count.
It never opens an inventory writer on an incomplete provider response and
does not invoke any publisher. The primary completion decision is unchanged.

The public board and exact detail must agree that a listing is public and
published before it can have an application URL. Workable documents that
[published jobs accept applications and non-public jobs do not](https://help.workable.com/hc/en-us/articles/115011883727-Managing-job-statuses-draft-published-internal-confidential-archived).
On Dec 12 the exact observed LawnStarter job rendered a real application
form in a browser, although it was for Latin America, not the US brief.
No application was sent. A posting timestamp still requires independent
same-day creation/publication detail corroboration.

### Publication and rollback

Collection permission does not authorize a Sheet append. Workable may only
be published when the native delivery step has both canary and separate
publication flags enabled and exactly the configured registered client and
destination match. The defaults keep all retained Workable rows out of new
batches; established-provider rows remain eligible. A previously prepared
unpublished Workable batch is blocked. For a journaled batch, turning off
publication allows only confirmed read-back reconciliation; it never sends a
new append. An ambiguous append stays unresolved rather than being resent or
deleted. This applies to the next invocation; it does not retract a request
already sent by a running job.

The optional detail budget remains eight. A ninth fresh lead is explicitly
reported as budget exhaustion and defers the whole board; no database is
opened for that incomplete observation. Do not treat this as zero available
vacancies or silently raise the budget.


## Reviewed public board intake

The existing four account identities are visible on their employer-hosted
Workable career pages: [Flosum](https://apply.workable.com/flosum/),
[LawnStarter](https://apply.workable.com/lawnstarter/),
[Methods](https://apply.workable.com/methods/), and
[Moneyfarm](https://apply.workable.com/moneyfarm/). The review records the
identity and actual review window; it did not query the employer API or
establish a fresh job, current health, or permission to publish.

Ordinary discovery can queue this fixed, independently reviewed set once.
It does not overwrite known candidates or their evidence, resolve case aliases
by guessing, or directly admit boards. The same capped health selector and
Workable widget response checks decide admission. A never-admitted reviewed
board remains eligible only while its 48-hour review is current; independently
discovered or previously admitted boards retain the ordinary health policy.
The inventory workflow already skips its standalone one-board canary when the
ordinary plan selects Workable. Publication scope and matching are unchanged.
