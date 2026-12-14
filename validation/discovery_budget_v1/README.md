# Discovery budget shadow, v1

This opt-in, offline replay asks whether the current logical health-check cap can
protect the current admitted active snapshot and still offer room for first
probes. No workflow or runtime code imports it. It uses no network, database
connection, credentials, Sheet or mutable settings. The parity fixture uses
a disposable local SQLite database to run the existing selector unchanged.

## Why

Discovery runs #196 and #197 each spent 300/300 health checks in the expiry
guard and admitted no new boards. More than 3,500 discovered candidates still
had no check. Those two runs are observations, not a population or a cadence
guarantee: #196 and #197 started about 16 hours 52 minutes apart; the
nominal cadence is not evidence of a future opportunity. The live selector
protects active boards within six hours of the 48-hour admission expiry. A
nominal eight-hour gap can also place a board outside that guard now yet
past its expiry by the next opportunity.

## Model

- One logical check per board, at most 300 per opportunity; this is not an HTTP
  request count. Fetches, retries, enrichment and provider success rates are
  not inferred, simulated as extra capacity, or changed.
- Existing active proof is reviewed at +24 hours and retains the unchanged
  48-hour age. Use earliest hard deadline first with the known opportunity
  windows. Existing six-hour guard renewals keep the current opportunity.
  Each future opportunity must carry its own independently evidenced unused
  check budget after other commitments, not inherit the nominal cap. Current
  budget use must also be explicit. Use a positive, explicitly attested
  duration covering the entire serial window (including completion, retry
  backoff, and recording the health proof). A window counts only if its
  worst-case completion precedes expiry; equality is too late. Overlapping
  windows, missing/malformed budgets, and unattested timing fail closed.
- Only the current opportunity’s remaining demonstrably feasible space can be
  proposed for first probes, bounded by half of the same slot capacity. A complete
  snapshot and an explicitly proved replay timeline are required; neither a
  fallback/unknown read nor nominal cron is evidence. If existing work is
  infeasible in the supplied windows even without probes, the result names
  the unprotected synthetic boards and allocates zero probes.
- A planned renewal is not a health result; a planned first probe is not an
  admission. The model does not retry misses, renew evidence without a health
  result, evict old boards, or extend the age.
- Scope is a single renewal cycle of the fresh active overlay. The live urgent
  queue also includes previously admitted rows whose last result remains active
  but whose proof is already expired; the shadow does not model that overdue
  recovery work, so it is not a claim of free live headroom. Before expanding
  this model, account for nonactive retry work, realized success/duration,
  missing windows, continued renewal demand from any new boards, and the
  separate job collection and delivery checks. Do not infer that every unused
  model slot is safe live capacity or that spending the same logical budget
  spends the same HTTP or database budget.

## Reproduce

Run pytest on tests/test_discovery_budget_replay.py. Synthetic fixtures cover
300/300 urgent, staggered evidence, capacity shortfall, a missing opportunity,
incomplete proof, and routine evidence outside the six-hour guard that would
expire before the nominal next slot. Recovery fixtures also exercise a
budget-constrained future window, and windows starting just before, ending
exactly at, and ending just before expiry. Their five-minute completion bound
is a synthetic test input, not a measured or proposed production threshold.
No production experiment is performed.


## Recovery split after the approved five-board pilot

Two report ZIPs were read without opening a production database:

- [#197 discovery](https://github.com/NicoCipher/JobSift/actions/runs/49229738079)
  artifact 16725034089, ZIP SHA-256
  `62dcb602b973bf39a11cde54f236562cb738576dbbee1fcf630a71ec722beda8`.
- [#198 pilot](https://github.com/NicoCipher/JobSift/actions/runs/49348525110)
  artifact 16788133749, ZIP SHA-256
  `f0d73e1b8ce75848f50d60fed18ac257966440905509d6bfd2e4595c6bc1053e`.

#198 used all 300 checks in the existing expiry guard: 297 active, two
invalid and one valid-empty. Of the reviewed five, two were queued,
three were already known, and none was probed or admitted. The report
does not tie the two insertions to exact identities. At #198's
17:30:47.893347 UTC snapshot, all 897 #197 overlay identities still
had unexpired, unchanged proof; 297 proofs bearing the #198 timestamp
were outside #197's fresh overlay, and the final overlay had 1,194.
These facts do not recover what the 297 looked like immediately before
their probes or establish that they were eligible overdue work.

The #198 end-of-run overlay was already back under deadline pressure:
598 were at least 24 hours old, and 299 proofs expired by the next
nominal 00:43 UTC opportunity. Its first published-evidence deadline
was Dec 15 00:35:04.999890 UTC, almost eight minutes earlier. The two
actual report timestamps were 10h43m48.583245 apart, not the nominal
eight hours. The used 300-check slot cannot be counted a second time.
A later nominal slot cannot preserve even that earliest expiry. This
is not permission to run another slot or proof that timing alone was the
only issue.

`recovery.py` adds an explicitly disabled one-cycle alternative. It
requires separate complete evidence of every fresh active proof and
of the due, strictly expired rows whose latest classification was still
active, plus proved unused capacity and opportunities. All fresh active
proofs are protected (no productivity score is assumed). Only after an
entire protected renewal schedule is feasible can a first-probe lane of
at most 15 logical checks (5% of the same 300) precede that known overdue
recovery work. Remaining current space can recover verified overdue rows.
It neither revokes worthless-looking boards nor spends an unknown budget.
Still-active fresh and strictly overdue cannot overlap; unknown evidence,
missing windows, infeasible deadlines, or an already exhausted slot do not
create safe probe headroom. Recovery does not authorize a board to remain
active until it actually passes health again.

Run `pytest -q tests/test_discovery_recovery_split.py`. The model fixtures
use the observed long gap and the #198 earliest-expiry lower bound,
not raw employer records or live reserve figures. They prove zero
*modeled* protected misses only when safety premises hold; the archive
does not supply a prospective guarantee, a production allocation or a
provider-success promise. The next safe decision requires a current,
complete read-only split (including latest status and due windows),
attested unused budget for each window, and an earlier proved opportunity
with evidence of its full completion bound before assigning any production
space. No active pipeline or workflow uses this replay.

## Relationship to the runtime guard

The default-off runtime guard in [#169](https://github.com/NicoCipher/JobSift/pull/169)
validates externally attested reservations against the existing selector. It
does not use this replay to choose work. This replay calculates counterfactual
schedules and can propose placements that the runtime guard would not allow:
it neither preserves the real baseline candidate selection nor has an
authoritative list of deferrable overdue rows. Its outputs must not supply
runtime reservations, permissions, or a live capacity estimate.
