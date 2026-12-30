# Isolated encrypted link report (code-only contract)

This is a standalone serializer and recipient-only encryption helper. It does
not select jobs, call a source, verify application forms, read the production
store, configure a workflow, upload an artifact or deliver links to Sheets.
All code tests use synthetic keys and synthetic public-route-shaped URLs.

## Producer/recipient boundary

1. A future, separately authorized local recipient generates a **new** X25519
   key pair for each report with `generate_recipient_key()`. Keep the private
   object/key locally protected. `recipient_public_key(key)` returns only the
   canonical unpadded base64url public key. Do not send a raw private key or a
   pre-existing credential as this input. No local key persistence is added
   by this module; the caller would own a secure local lifecycle.
2. A separately authorized isolated producer would accept only that public key
   and its exact actual GitHub run ID and attempt, and pass a tuple of at most
   60 independently selected and classified `PrivateLinkRow` values to
   `seal_private_link_report`. The result is ciphertext envelope bytes. The
   producer does not receive the recipient's private key; a fresh sender
   ephemeral X25519 key and randomized 96-bit AES-GCM nonce are used each call.
3. A local recipient must independently identify the approved artifact's
   trusted producer/run/attempt before decrypting using
   `open_private_link_report(key, envelope, run_id=..., attempt=...)`. Ordinary
   public-key encryption is **not a sender signature**: anyone holding the
   public key can make new ciphertext. AEAD prevents alteration of an existing
   authenticated envelope, not substitution by a different sender with access
   to a public key. The caller must verify artifact provenance and must not
   treat a decrypted report as delivery authority.

## Wire and data contract

Version `private-link-report-v1`, fixed purpose `isolated-job-link-evidence`.
Canonical ASCII JSON envelope, exactly version, purpose, positive bounded run
ID, positive bounded attempt, canonical recipient/ephemeral public keys,
random nonce, and ciphertext (including 128-bit tag), unpadded base64url for
binary fields. X25519 shared secret is expanded with HKDF-SHA256 to 32 bytes,
with a fixed domain separator and canonical full header as context. AES-256-GCM
authenticates the same header, binding version, purpose, both keys, nonce and
exact run/attempt. No alternative parsing, fallback or automatic retries.

The plaintext schema contains only `rows`; each row has exactly `provider`,
`region` (`us` or `eu`), `url`, `disposition` (`review` or
`employer_verified`), `application_form_visible` (boolean). The latter is a
separately supplied observation of visible exact application form controls,
not submission, approval, proof of a job's publication date, or proof that a
link was sent to a Sheet. Even a Review candidate can have visible controls
but lack other proof. The report is not a publisher or verification decision.
No arbitrary titles, descriptions, error messages, secrets, raw provider
payloads or separate index/posting IDs are included. URLs alone carry the
minimal exact provider coordinates needed by the authorized recipient.

Recognized exact hosted routes only, using existing provider identity helpers
where available; no generic custom-domain URLs, credentials, encoded path
separators, alternate hosts/ports, fragments, controls, unknown query strings,
redirect expansion or guessed URL. Conservative exclusions from the report are
not changes to the sourcing or delivery pipeline. The report does not give
permission to follow any URL. Each URL is bounded to 1024 ASCII characters;
maximum plaintext 80 KiB, envelope 112 KiB, at most 60 rows. Duplicate exact
provider/region/URL within one report (including conflicting labels) fails;
this is not the cross-region delivery history/dedupe policy. Empty reports are
allowed. Both serialization and decryption revalidate schema and bounds;
invalid/low-order/noncanonical keys, wrong recipient/run/attempt, malformed or
unknown fields and altered tags all fail with the same static error. No logs
or public raw reports are created. Private row text is excluded from repr.

Actual hosted workflow installation/execution, local protected key
storage/handoff, source requests and artifact upload/download are not performed
by this module and remain separately gated.

## Local synthetic runtime integration (no workflow change)

The existing disposable `verify-live` dual-region route can now explicitly
accept a recipient public key and local ciphertext output path, with exact
first-attempt manual-main context from the runner environment. The CLI options
are `--private-report-recipient=<public-key>` and `--private-report-output`;
both required together and explicit Europe rehearsal scope required. Pass the
recipient in equals form because a canonical base64url key may begin with
`-`; never remove those key bytes or rewrite the encoding. This initially local-only
runtime is exercised only with synthetic transports; the subsequent explicitly
approved workflow-code wiring below is not published or activated.
The runtime validates key exchange and context before provider credentials;
ordinary default mode is unchanged. Existing dual record and employer request
caps, route selection, independent form probes and prior-region halt are
unchanged. The added evidence capture occurs only after actual fresh/strong
selected disposable Review results, and only in memory. Uncertain index-only,
stale, mismatched, suppressed, or explicitly closed candidates never enter
this ciphertext. A later terminal detail (including a missing Job) or form
negative blocks the same exact employer request identity across retries and
regions, regardless of a different friendly slug. If a closure cannot prove
its exact posting binding, the report conservatively holds the possibly
affected scope. A later actual authoritative stale date for the same secure
posting also withdraws prior selected regional evidence; unknown publication
or a different region mismatch is not treated as authoritative stale. Workday
closed details have no authoritative requisition ID
for alternate external path aliases, so their source board is held. This is
report filtering only, not an inventory or delivery-state change. A strong selected official match without visible exact form
is labeled Review; with independently visible exact form it is labeled
employer_verified plus true form signal only when the selected canonical and
application URL pair equals the exact pair actually probed. A redirected
positive uses the observed final exact endpoint, not a guessed application
URL. A changed selected pair remains Review even if an earlier same-ID form
was visible. Neither is a Sheet receipt.

Unknown/error or no typed evidence withholds the private report. A known
controlled bounded quota/throttle partial may preserve already observed
selected evidence without changing the aggregate partial status, request
counts, or retry behavior. The ordinary CLI's aggregate exit convention is
unchanged (the existing workflow summary independently rejects partial).
Private mode removes exact posting IDs from its ephemeral aggregate and adds
only a sealed/withheld status and count. A local ciphertext file is created
exclusively, mode 0600, without writing a private plaintext report. It is not
created after unexpected runtime exception. Producer provenance remains a
separate trust requirement. Any actual isolated provider test, publication or
artifact use remains separately gated.

## Local workflow-code wiring (explicitly approved; not published or run)

The new optional `private_link_report_recipient` public workflow input defaults
blank. It is only for the existing disposable dual-region Headcount check;
other usage/index/board/optional-provider modes are mutually exclusive with
it. A preflight step before source credentials validates the canonical public
key (including low-order exchange), exact self repository ID/name/owner,
manual event, main ref, exact `review-source-search.yml` workflow ref/name and
matching current workflow/run SHA, positive canonical run ID and first attempt.
The actual private runtime rechecks this context before provider credentials.
This is trusted runner-context binding, not an independently queried live
metadata attestation. No actual public metadata request is added.

Private mode selects a fresh explicitly local SQLite repository independent of
the deployment repository factory, rejects inherited production database or
Sheet credentials, non-SQLite backend and proxies, and uses direct HTTP
clients if constructed. Existing default route and its request caps are
unchanged. Runtime output is a fixed local ciphertext file under runner.temp;
ordinary ephemeral aggregate contains only counts/status, never private row
payload, and is not an artifact. An authenticated-context-shaped ciphertext
is structurally checked before the workflow summary writes only
`private_report_ready=true`. This producer-side check does not decrypt or
prove AEAD authenticity: the recipient must validate the tag and expected
context, and establish the exact trusted artifact provenance independently.

The local workflow code configures only that fixed ciphertext file for
`actions/upload-artifact@v4`, one day retention, no new permissions. The
artifact name is bound to exact run and attempt; no path wildcard or raw
aggregate is uploaded. A controlled partial can signal readiness and still
fail the existing summary exit; unknown/unexpected failure or no evidence
cannot signal readiness. No actual workflow dispatch, artifact upload,
private-key transfer, hosted retrieval or production setting change has
occurred; tests exercise only local fake context/shell/summary. Hosted
authenticity, action behavior, key lifecycle/retrieval and actual source yield
still require separately approved validation.
