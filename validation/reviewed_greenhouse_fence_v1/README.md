# Synthetic exact-cohort first-request fence

This offline fixture composes the reviewed ownership result from #172, the
existing renewal planning logic from #169, and the ordinary request builder
against a mock transport. It has no runtime caller, persisted capability,
issuer, scheduler, source change, registry or database access. No real leads,
URLs from private sources or response bodies are used. The synthetic receipt
is an input, not a claim that real capacity or authority exists.

The fixture keeps a proposed seed outside ordinary work. The existing budget
logic must preserve the protected renewals and name the exact reviewed seed,
not any first probe; an explicitly deferable overdue choice funds at most one
request in the existing full synthetic slot. At the mock physical egress
boundary, require the independently supplied opaque permit, exact identity,
review-manifest hash, slot/generation and original capture expiry. Burn the
single allowance before sending, even if the mocked request gets throttled.
Wrong, absent, stale, unrelated, replayed or competing capabilities cannot send
within the same fixture process.

The restart counterexample is intentional: two independent in-memory fences
can use the same synthetic receipt. This is **not a persistent capability**
and does not fence any legacy or ordinary caller. Before production, keep
reviewed-only escrow outside the already-selectable source table; existing
writers and readers do not enforce an escrow state. A real owner would need an
independently attested, durable, atomic per-slot/per-identity consume record,
an exact current-membership recheck and a common physical egress gate used by
every relevant caller. Do not infer these from an ordinary queue insertion,
clock field, #172 ownership manifest, or #169 planning result. A burned but
uncertain request must not be replayed; reconciliation and health admission
are separate responsibilities.
