# Historical operator job state

`job-scout history import` records prior operator job-link evidence without creating synthetic current postings. The ledger is client-scoped and stores each original URL, conservative normalized URL, optional supported source identity, workbook checksum, sheet, row, and status.

Every imported row, including `Applied`, `Not Applied`, and blank/unknown rows, represents a vacancy that was already surfaced. Delivery selection suppresses a current matched posting only for that same client when its exact source/board/provider identity or conservative normalized URL appears in the ledger. Collection, persistence, deterministic matching, and delivery-group behavior remain unchanged.

Run:

```sh
python -m job_scout history import --client taiwo --workbook /path/to/operator-history.xlsx --database jobs.sqlite3
```

The same workbook checksum and client combination is idempotent. Operator statuses are provenance, not matching decisions or a company blacklist.

Only explicitly named blacklist sheets (`Blacklist`, `Blacklisted`, or the archived V1 name `Blacklisted!!!!`, ignoring case and surrounding whitespace) are imported into a separate provenance table. Draft, backup, exclusion, negated and other ambiguous sheet labels are not explicit evidence; the original sheet name and row remain preserved for imported entries. This does not revise earlier imported records. Imported text and its legacy `kind` label are not proof of a canonical employer identity or an approved ban, and cannot affect matching or delivery until a separately approved blacklist policy exists.
