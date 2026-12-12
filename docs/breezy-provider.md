# Breezy HR public-board shadow

Scope: Bitdeer, Uvation, Next Generation Inc and NationsBenefits only. This
draft does not activate a provider, write a database, or publish a link.

Read the official hosted portal /json feed and corroborate the exact posting
on its Breezy page. Stable board and posting IDs are independent of the title.
The same-board application link must be present on that exact page; redirects
and different roles do not qualify. Read the job page's structured datePosted
rather than the feed's activation date. One Bitdeer ID showed December 10, 2026
in the feed but November 6, 2024 on the posting page; its old date wins.
No datePosted means no proven fresh posting. [Breezy's posting guidelines](https://help.breezy.hr/en/articles/5297503-job-posting-guidelines)
also distinguish refreshes from new posts; lifecycle proof is needed before live use.

The four boards returned 476 unique IDs. Nine feed timestamps looked recent
during the initial check. The provider-hosted pages corroborated only three
within the rolling 72-hour window, and none matched the existing US software
brief at 19:43 UTC Dec 12. No links published. Preserve exact remote status and
structured regions; do not assume worldwide eligibility from one remote flag.

Use `python -m validation.breezy_provider_v1.run` for bounded read-only review.
Use `python -m pytest -q tests/test_breezy.py` offline. Before any admission,
verify repeat observations, source registry/fan-in and authoritative closure,
and existing matcher/delivery dedupe against a disposable dataset.

### Production-shaped test, without activation

Only the exact four reviewed boards are recognized in an isolated registry.
The real refresh planner, shard and verified fan-in passed on a disposable
database. No board was added to the live roster or workflow, and Breezy is
explicitly blocked at the publisher. A ninth fresh-looking candidate after
eight detail reads yields a partial board and explicit budget exhaustion,
not a claim of zero available jobs. The native pilot should share the same
one-board budget as Workable rather than starting a parallel writer.

A repeat read confirmed that Bitdeer's apparently recent rows resolved to
original public posting dates in November 2024 and July 2026. Uvation had no
newly corroborated original dates on this pass. Neither result was delivered.
