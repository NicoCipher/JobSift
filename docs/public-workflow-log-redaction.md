# Public workflow log redaction — not artifact confidentiality

This isolated code-only change limits the public stdout/stderr of six existing
hosted operations: inventory planning, inventory collection, bounded benchmark
planning, collection and fan-in, and Live JobSift. It does **not** change provider requests, registry,
plan/shard/manifest bytes, fan-in, delivery, durable state, credentials, or
workflow scheduling/permissions. Existing local CLI output remains unchanged
unless the optional public-summary sidecar is explicitly requested.

Inventory, shard and benchmark fan-in CLI operations compute aggregate-only sidecars from counters
already in memory rather than reading the full output JSON a second time.
The hosted step writes that tiny sidecar into a fresh private temporary
directory outside **every uploaded artifact**, suppresses all raw child
stdout/stderr, and prints only a second strict allowlist of fixed provider
counter names, numeric counts and the child outcome. Missing/malformed summary
means `summary=unavailable`, not fabricated zero or failed collection.
Sidecar writes are exclusive and cannot overwrite an existing machine file.
Benchmark fan-in projection omits run, registry and client identifiers, hashes,
exact timestamps and raw errors; only numeric metrics and a fixed status enum
are published. Benchmark plans/matrix, persisted database and report files are
unchanged.
The Live JobSift step preserves its existing raw `/tmp/jobsift-run-result.json`
bytes for the established manual export verifier, replacing `tee` with private
file redirection. A bounded read emits only selected/quota/funnel counts and
known action/status enums; unexpected values, raw errors, client/destination
IDs, selected titles/links and provider details are not printed. The underlying
child's exit code is preserved on success or error. No raw failure traceback
is printed by the hosted summary helper.

**Remaining critical privacy blocker:** existing public GitHub artifact uploads
are byte-for-byte unchanged. Inventory/benchmark plan and shard artifacts can
still contain private client briefs, job URLs/titles/descriptions and raw
provider errors; manual export still uploads selected CSV and private run-result
JSON. The incremental checkpoint cache and committed historical fixtures are
also separate concerns. Do not call this a complete public-repository privacy
fix, do not enable live sourcing or dispatch a production run on this basis.
Confidential artifact transport requires a separately authorized key/consumer
contract (existing cryptographic convention, no plaintext fallback), and
historical cleanup requires separate owner decisions. Frontend untouched.
