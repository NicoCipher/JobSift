# Offline employer-board root intake

The company/career board registry is potential seed material, not a job list.
A board root cannot demonstrate employer ownership, an active provider feed,
a current opening, a first publication date, remote scope, or permission to
deliver. This offline helper does not fetch, probe, persist, enqueue, register,
or publish anything. It does not modify live discovery or posting rules.

Call `intake_board_roots(urls, static_identities=..., admitted_identities=...)`
with plain URL strings and independently obtained sets of exact canonical
registry IDs. The function does no I/O. It returns deterministic deduplicated
seeds with counts, observed provider/instance, preserved coordinate spelling,
canonical root URL, registry membership, and a conservative disposition.
Rejected URLs are counted by reason but not echoed or stored.

- By default only exact hosted Greenhouse and Lever HTTPS authorities with one unencoded
  ASCII board segment and an optional trailing slash are accepted. Queries,
  fragments, credentials, alternate ports, posting URLs, employer sites, API
  routes and other providers are outside this first pass. These conservative
  exclusions need review, not an automatic guess.
- Greenhouse’s legacy/current host aliases deduplicate within an instance.
  A European Greenhouse root remains visible but held: the existing registry
  omits Greenhouse instance and its collector targets the global API. Same
  token roots across both regions are held, rather than merged or redirected.
- Lever global and EU have separate canonical IDs even for the same site.
  Slug casing follows the existing posting parser. Conflicting spellings in
  input or supplied identity sets are held, not silently merged.
- An unlisted compatible seed is `unverified_probe_only`. A future separate
  step would verify the employer link and exact provider feed before using the
  established discovery/admission process. The current freshness and delivery
  rules still apply to individual verified postings.

Only synthetic URLs belong in tests or committed examples; keep the original
private workbook and any real seed export out of the repository.

## Comparing new exports

Pass `extended=True` to include hosted Ashby and SmartRecruiters roots.
Combine the Board URL column from each new export with pending board roots
before intake. Supply current static and admitted identities on every pass.
SmartRecruiters tokens are case-folded to match the registry. Ashby tokens
retain case. The default stays narrow for existing review manifests.

Only unlisted, unambiguous seeds merit further investigation. Verify ownership
and direct provider health separately. Do not add probes on top of the
discovery budget. The existing health selector protects expiring admissions
first and shares the remaining multi-target capacity between first checks
and rechecks. This helper never writes into that queue.

For repeated intake from both exports and official hosted posting URLs, use
`discover_board_roots(urls, static_identities=..., admitted_identities=...)`.
It cross-checks the root against the existing historical posting parser and
deduplicates the combined inputs. Parameters, fragments and unknown domains
remain excluded. This is an offline review list only.
