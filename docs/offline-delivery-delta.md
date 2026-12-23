# Count newly visible confirmed links

Run `python -m job_scout.delivery_delta private-evidence.json` on already
captured records for **one** registered client tab. The default output is
counts only. Use `--include-links` only for private output. The tool does not
query Sheets or a database, set quotas, run sourcing, or write any rows.

The private input is one JSON object with:

- `registration`: the exact `ClientSheetDestination` record for the tab.
- `before` and `after`: full mapped tab captures. Each includes `client_id`,
  logical `destination`, `config_sha256`, aware ISO `captured_at`,
  `complete: true`, and `rows` (header and all cells as string arrays).
- `history`: opening suppression evidence. Each entry includes `client_id`,
  `as_of` equal to the opening capture time, `complete: true`, and both
  `links` and `delivery_group_ids` arrays. Use the existing eligible history
  scope: imported historical links, applicable observed/delivered links and
  delivery groups, and recognized legacy Sheet history. The paired U.S. and
  Europe clients require both histories. Do not substitute empty inputs for
  missing evidence or include unrelated clients.
- `receipts`: native `batch` result, matching `generation_id`, original
  `frozen_rows`, `export_before_sha256` / `export_after_sha256` from that
  generation's journal, and its own `before` / exact `after` captures. The
  tool reconstructs the registered publisher's fingerprints. A failed or
  prepared batch, even with a visible row, cannot prove a native delivery.

A result counts a distinct link present at closing, absent at opening and
from applicable prior identity/group history, with matching exact native
confirmation during the window. Manual rows without that proof, duplicate
rows, prior links and confirmations not present at closing are separate
counts. No role counts, region inference, append timestamp or causal board
attribution are derived from this result. A delayed confirmation is not
retimed to the original uncertain append.

Only use actual private captures. Hash reconstruction checks consistency
with the saved native journal, not external authenticity, completeness or
a snapshot that was never captured. Keep inputs and any URL output out of Git
and public workflow logs.
