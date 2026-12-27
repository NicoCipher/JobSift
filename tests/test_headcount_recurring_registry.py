"""Existing registry binding; no network or new employer admission."""
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from job_scout.headcount_recurring_registry import bind_recurring_registry
from job_scout.production_registry import ProductionTarget, load_production_registry, sha256_json
from job_scout.storage.shared_index_journal import IndexJournalHeld

NOW=datetime(2026,12,27,15,tzinfo=UTC)


def test_static_and_exact_existing_admitted_overlay_are_separate():
    base=load_production_registry(Path('config/source_registries/production_active_v1.json'))
    digest=sha256_json(base.model_dump(mode='json'))
    static=bind_recurring_registry(base,expected_base_sha256=digest,admitted_snapshot=None,mode='core',observed_at=NOW)
    assert not static.dynamic_overlay and len(static.entries)==1437
    target=ProductionTarget(source='smartrecruiters',target_identity='smartrecruiters:fixture',
                            coordinates={'board':'Fixture'},company_hint='Fictional')
    evidence={'target_identity':target.target_identity,'health_checked_at':NOW.isoformat(),'health_evidence_sha256':'a'*64}
    # This synthetic witness represents a separately admitted existing target,
    # not a new source candidate or independently established real authority.
    mixed=bind_recurring_registry(base,expected_base_sha256=digest,admitted_snapshot=([target],[evidence]),
                                  mode='mixed',observed_at=NOW)
    assert mixed.dynamic_overlay and len(mixed.entries)==2045
    assert mixed.approved_companies()[target.target_identity]=='Fictional'
    with pytest.raises(IndexJournalHeld):
        bind_recurring_registry(base,expected_base_sha256=digest,admitted_snapshot=None,mode='mixed',observed_at=NOW,
                                expected_registry_sha256=mixed.approved_registry_sha256)
    with pytest.raises(IndexJournalHeld):
        bind_recurring_registry(base,expected_base_sha256=digest,admitted_snapshot=([target],[{
            **evidence,'health_checked_at':(NOW-timedelta(hours=49)).isoformat()}]),mode='mixed',observed_at=NOW)
