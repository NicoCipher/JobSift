# Delivery reporting: quota, observation and confirmation

The existing status field `delivered_today` answers **how much of the
destination's daily quota is counted**. It unions normalized URLs first
observed on the destination during the profile's local day with frozen URLs
from batch rows whose delivery was confirmed that day. It is not a count of
JobSift-only writes, all visible rows, or first appends. Do not change quota
arithmetic to make the reporting label match a different metric.

| Evidence | Safe label | Do not claim |
|---|---|---|
| Existing `delivered_today` | Destination links counted toward today's quota (observed or batch-confirmed) | JobSift added N links today |
| First observation with no exact native batch confirmation | Destination link first observed today; writer and append time unverified | Manual, automated or first posted today |
| Exact registered Sheet after-image and native delivery ledger | JobSift batch delivery confirmed today | The append happened today or at `delivered_at` |

A synthetic registered-Sheet gateway lands one batch at 22:59 UTC (23:59
Lagos), then loses the reply. Exact after-image recovery at 23:01 UTC (00:01
Lagos the following day) confirms it without sending another row. The local
batch and export timestamps record the 23:01 confirmation; the only source
for the original 22:59 append is the test gateway's clock. If the Sheet was
observed before midnight, the same URL can consume quota on both local days
through different evidence. If first seen after midnight, the observations
and confirmations dedupe to one URL on that day and give no count on the
prior day. A manually seeded, observed row can also consume quota with no
native batch and no export entry.

Do not backdate a recovered delivery or infer a missing append day from a
prepared timestamp, first observation or exact after-image alone. Keep an
unknown append day unknown. A future append-day metric would need independently
verified append-time provenance and a defined timezone; that is out of scope
for these regressions and no live report or quota is changed here.
