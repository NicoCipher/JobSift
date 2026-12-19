# Read-only Workable comparison

Run from the repo root with the standard JobSift Python dependencies:

```sh
python -m validation.workable_provider_v1.compare
```

Optionally replace a provider's sample by passing its flag once or twice, for
example `--workable methods --workable lawnstarter`. The provider reads start
in parallel with one shared UTC clock and the same US remote software brief.
The cap is 12 public GETs per run. Each board gets a listing request and
Workable gets the remaining slots for job details, split across its sample
boards. No redirects or transport retries. The native Workable collector may
spend a spare detail slot on its existing bounded transient retry.

The JSON distinguishes feed rows, normalized rows, in-window date signals,
matcher decisions, and incomplete boards. Ashby's last-published date is not
independent proof of first publication. A match candidate is not a verified
delivery: this tool does not prove posting lineage, consult delivery history,
publish a link, connect to a database, or change any schedule or registry.
