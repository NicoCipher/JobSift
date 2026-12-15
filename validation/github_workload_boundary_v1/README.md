# GitHub workload and independent owner boundary (offline only)

This fixture does not acquire a token, open a URL, discover keys, modify a
workflow, enroll an issuer, use a live variable, or contact a DB or Sheet.
It uses only local synthetic RSA and Ed25519 keys with the already installed
Google Auth JWT implementation. There is no new dependency or product caller.
Google Auth verifies the RS256 JWS, audience, iat and exp. The boundary pins
one algorithm, explicit kid and single audience, rejects token-directed key
material/URLs/critical extensions, and separately validates exact identity,
nbf, lifetime and epoch. It accepts no delegated/reusable workflow in this
narrow direct-workflow specimen.

A trusted control plane must supply both exact expected workload policy and
an independently published key snapshot hash. The snapshot binds issuer,
UTC validity and key IDs to SHA-256 of canonical RSA SPKI public keys. It
must not be derived from the request header, body, or an unverified endpoint.
Unknown, tampered, expired or ambiguous pins stop. Real key rotation requires
a separately approved provisioning path and short-lived verified keysets.
No fallback or general JWKS/cache implementation is provided.

The verified GitHub claims are compared with the already certified native
envelope from #181, including exact repository, owner/repository IDs,
audience/subject, branch ref, workflow file ref/SHA, run and attempt, JTI and
claim times. Re-parse the typed report, require a complete non-replayed
success without local authorization holds or deferral, and compare its exact
hash, run, artifact set and timestamps with the signed envelope. #174 still
owns native artifact/membership/authority verification; the boundary does not
replace it. A real-looking GitHub assertion alone does not
establish an owner’s approval or attest artifact bytes. An independently
supplied signed owner step-up approving that exact native envelope and its
#174 reference is still checked by the existing #181 verifier. No shared
owner-cookie acceptance, template grant, first send, or alternate issuer.

This helper returns proof input only. Actual authority still requires a
protected issuer that authenticates the human and verifies the workload and
immutable artifact under an approved live policy; a private masked privilege
and role-separation audit; and the existing #173–176 same-writer-lock
consume-and-prepare review transaction. Receipt reuse, quorum, revocation,
deployment and a subsequent send remain separate. Do not enable from these
synthetic checks.
