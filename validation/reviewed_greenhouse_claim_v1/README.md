# Disposable PostgreSQL claim rehearsal

Validation only; this SQL is not an application migration or deployment
recommendation. No runtime imports, provider access, real seeds, workflow
changes, or production permissions. Tests use the existing local disposable
PostgreSQL fixture, synthetic data and a mock Greenhouse transport.

The fixture keeps reviewed ownership in private escrow, never in the ordinary
source queue. An independent synthetic #169 placement consumes at most its
reserved first checks out of the same existing slot. A narrow worker role may
call the claim and finish functions but cannot see or modify escrow, reserve
slots, or write the ordinary queue. The claim uses the existing discovery
transaction lock, locks the slot, rechecks the exact generation/attestation,
identity/manifest/permit, current dynamic exact or case-alias membership, and
server-clock expiry. The committed unknown state burns the slot before mock
egress. It cannot be replayed by a second session, after reconnect, or when
a prior send/commit result is uncertain; a receipt can record an outcome once
without freeing capacity.

This is not a deployed capability. The fixture does not authenticate a live
issuer or current checked-in static registry, and it does not fence any old
request path. The ordinary legacy role cannot see or spend escrow, but it
can independently discover that employer after the claim transaction ends;
the standard selector can then pick it without calling this guard. An
all-caller physical-attempt guard, authoritative current static/dynamic
membership, trusted capture/review and slot issuer, and durable reconciliation
for unknown sends must be separately designed and reviewed. Do not hold the
discovery lock across network as a workaround, insert a private seed into the
shared queue, or promote mock active to live admission.
