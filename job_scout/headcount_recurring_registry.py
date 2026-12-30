"""Bind the existing employer registry once, never infer board authority from a lead.

The protected caller authenticates the committed base registry and, when
resource-admitted, the actual existing admitted_snapshot read. This helper
creates no new collector or database, performs no request, and cannot grant
scope. The standing owner policy still independently pins the exact map hash.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from job_scout.operator_clients import provisioning_payload_sha256
from job_scout.production_registry import ProductionSourceRegistry, ProductionTarget, sha256_json
from job_scout.storage.shared_index_journal import IndexJournalHeld, _sha

_CORE=frozenset({'greenhouse','lever','smartrecruiters','workday'})
_NATIVE_REGISTRY=frozenset({'ashby'})


@dataclass(frozen=True)
class RecurringRegistrySnapshot:
    entries: tuple[tuple[str,str], ...] = field(repr=False)
    base_sha256: str = field(repr=False)
    admitted_evidence_sha256: str | None = field(repr=False)
    approved_registry_sha256: str = field(repr=False)
    mode: str
    dynamic_overlay: bool
    observed_at: datetime

    def approved_companies(self):
        return dict(self.entries)


def bind_recurring_registry(base, *, expected_base_sha256, admitted_snapshot, mode, observed_at,
                             expected_registry_sha256=None):
    """Static committed registry or exact authoritative dynamic overlay, never new scope.

    ``admitted_snapshot`` is None only for an explicitly authorized static-only
    run. Otherwise the protected caller passes the single result of the
    existing SourceDiscoveryStore.admitted_snapshot under current resource
    admission. Optional native ATSs use their existing explicit native grant;
    the static Workable canary is not promoted into the core registry.
    """
    try:
        if (type(base) is not ProductionSourceRegistry or not _sha(expected_base_sha256,64)
                or type(observed_at) is not datetime or observed_at.tzinfo is not UTC
                or mode not in ('core','mixed')):
            raise ValueError('registry scope held')
        # Revalidate nested mutable Pydantic models through the exact schema.
        checked=ProductionSourceRegistry.model_validate(base.model_dump(mode='json'))
        if sha256_json(checked.model_dump(mode='json'))!=expected_base_sha256:
            raise ValueError('registry scope held')
        allowed=_CORE|(_NATIVE_REGISTRY if mode=='mixed' else frozenset())
        admitted=[]
        evidence_digest=None
        if admitted_snapshot is not None:
            if type(admitted_snapshot) is not tuple or len(admitted_snapshot)!=2:
                raise ValueError('registry scope held')
            targets,evidence=admitted_snapshot
            if type(targets) not in (tuple,list) or type(evidence) not in (tuple,list) or len(targets)!=len(evidence):
                raise ValueError('registry scope held')
            checked_evidence=[]
            seen=set()
            for target,item in zip(targets,evidence,strict=True):
                if type(target) is not ProductionTarget or type(item) is not dict or set(item)!={'target_identity','health_checked_at','health_evidence_sha256'}:
                    raise ValueError('registry scope held')
                current=ProductionTarget.model_validate(target.model_dump(mode='json'))
                at=datetime.fromisoformat(item['health_checked_at'])
                if (current.target_identity in seen or item['target_identity']!=current.target_identity
                        or at.tzinfo is not UTC or not observed_at-timedelta(hours=48)<=at<=observed_at
                        or not _sha(item['health_evidence_sha256'],64)):
                    raise ValueError('registry scope held')
                seen.add(current.target_identity)
                admitted.append(current)
                checked_evidence.append(item)
            evidence_digest=provisioning_payload_sha256({'admitted':sorted(checked_evidence,key=lambda x:x['target_identity'])})
        # Preserve current existing static-wins behavior; conflicting coordinate
        # aliases are held, not silently promoted by an index observation.
        merged={}
        for target in [*admitted,*checked.targets]:
            if target.source not in allowed:
                continue
            old=merged.get(target.target_identity)
            if old is not None and (old.source!=target.source or old.coordinates!=target.coordinates):
                raise ValueError('registry scope held')
            merged[target.target_identity]=target
        approved={k:v.company_hint for k,v in sorted(merged.items())}
        digest=provisioning_payload_sha256(approved)
        if expected_registry_sha256 is not None and (not _sha(expected_registry_sha256,64) or digest!=expected_registry_sha256):
            raise ValueError('registry scope held')
        return RecurringRegistrySnapshot(tuple(approved.items()),expected_base_sha256,evidence_digest,digest,
                                         mode,admitted_snapshot is not None,observed_at)
    except Exception:  # noqa: BLE001 -- registry/provider identities remain private.
        raise IndexJournalHeld('recurring registry scope held') from None


def validate_recurring_registry_snapshot(snapshot, *, expected_registry_sha256, now, issued_at):
    """Recheck an independently witnessed immutable map at the standing boundary."""
    try:
        if (type(snapshot) is not RecurringRegistrySnapshot or snapshot.mode not in ('core','mixed')
                or type(now) is not datetime or now.tzinfo is not UTC
                or type(issued_at) is not datetime or issued_at.tzinfo is not UTC
                or type(snapshot.observed_at) is not datetime or snapshot.observed_at.tzinfo is not UTC
                or not issued_at<=snapshot.observed_at<=now
                or now-snapshot.observed_at>timedelta(minutes=30)
                or not _sha(snapshot.base_sha256,64) or type(snapshot.dynamic_overlay) is not bool
                or (snapshot.dynamic_overlay and not _sha(snapshot.admitted_evidence_sha256,64))
                or (not snapshot.dynamic_overlay and snapshot.admitted_evidence_sha256 is not None)
                or type(snapshot.entries) is not tuple or not snapshot.entries
                or not _sha(expected_registry_sha256,64)
                or snapshot.approved_registry_sha256!=expected_registry_sha256):
            raise ValueError('registry scope held')
        allowed=_CORE|(_NATIVE_REGISTRY if snapshot.mode=='mixed' else frozenset())
        if any(type(pair) is not tuple or len(pair)!=2 or type(pair[0]) is not str
               or type(pair[1]) is not str or ':' not in pair[0]
               or pair[0].split(':',1)[0] not in allowed or not pair[0].split(':',1)[1]
               or not pair[1].strip() for pair in snapshot.entries):
            raise ValueError('registry scope held')
        if tuple(sorted(snapshot.entries))!=snapshot.entries or len(dict(snapshot.entries))!=len(snapshot.entries):
            raise ValueError('registry scope held')
        if provisioning_payload_sha256(snapshot.approved_companies())!=expected_registry_sha256:
            raise ValueError('registry scope held')
        return snapshot
    except Exception:  # noqa: BLE001 -- registry identities remain private.
        raise IndexJournalHeld('registry scope held') from None
