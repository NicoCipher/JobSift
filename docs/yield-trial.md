# Offline window accounting

Run `python -m job_scout.yield_trial private-evidence.json` on existing private
captures only. Do not start or re-run anything to fill missing values. This
report cannot prove which board or run caused a delivery or that all runs in
a day were captured. It never calculates a yield rate or prints job URLs.

Input fields:

- `window_start`, `window_end`: aware ISO timestamps with opening before closing.
- `runs`: optional array of native fan-in reports, each wrapped under `fan_in`.
  Use original non-replayed receipts whose full collection interval falls in the
  window. Failed and partial checks are counted; local authorization holds are
  separate because no board check happened. Collection time is a sum of interval
  durations, not workflow duration or elapsed wall time over multiple runs.
- Optional `cost` alongside a run's `fan_in`: private measurements transcribed
  from the **same captured** run/artifact, bound by exact `run_id` and
  `artifact_set_sha256`. `requests` needs `count`, `complete: true` and
  `basis: "logical_ats_calls_including_retries"`; don't use check counts,
  wire/transport connection counts, or only the providers that emit counters.
  `workflow` needs the captured positive numeric `id` and `attempt`,
  `status: "completed"`, `started_at`, and `completed_at`; times must enclose
  collection. Missing cost for any included run makes that total unknown.
  These bindings check consistency, not external authenticity or archive completeness.
- `regional_captures`: optional `US` and `Europe` keys with raw private
  [delivery evidence](offline-delivery-delta.md) for their exact configured
  paired clients. Both captures must match the report window; either can be
  absent. The tool invokes the existing receipt reconciler, not a caller-produced
  list of URLs or region labels. Counts refer to the registered tabs, not
  inferred job geography; they are separate and never added together.

A zero is a measured value or zero confirmed additions in a supplied complete
tab comparison. Missing data stays null. Keep captures out of Git and public
logs. No database transfer estimate is made from these inputs.
