# Strict-generation scope probe (disposable only)

The explicitly enabled validation functions read an already-copied SQLite fixture or an idle disposable psycopg handle. They never resolve a production connection, instantiate a repository, read external Sheets, or prepare, publish, reconcile, or mutate a batch. SQLite opens the existing file in ro mode; PostgreSQL opens a timed repeatable-read READ ONLY snapshot on the supplied handle and always rolls it back. No runner, workflow or CLI imports these functions.

The caller must attest the exact target and one authority kind plus revision and SHA. Managed requires the matching valid database record; file needs independently supplied plan and brief bytes and successful absence of any overlapping managed reservation. The probe holds on incomplete/competing authorities or an incomplete or mismatched frozen-generation scope; stale unpublished candidates are read, not discarded. The output exposes only outcome/reason/source-kind, not rows, links, hashes or identities. Exact comparable means scope matches this snapshot, not evidence of a past append or authorization for a new one.

Use the disposable SQLite and PostgreSQL regression tests in tests/test_strict_generation_scope_probe.py. No automatic activation or live evidence is inferred.
