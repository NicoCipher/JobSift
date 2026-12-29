"""Provider-backed pilot is a distinct bounded policy, not a ledger substitute."""

import sys
import types
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta

import pytest

from job_scout import neon_provider_backed_pilot as pilot
from job_scout.managed_receipt_release import ManagedReleaseApproval
from job_scout.neon_project_meter import FreePlanObservation, ProjectTransferObservation

NOW = datetime(2026, 12, 27, 19, 50, tzinfo=UTC)
DEADLINE = NOW + timedelta(minutes=5)
APPROVAL = ManagedReleaseApproval(
    client_id="fixture", profile_id="fixture-profile", destination_id="fixture-dest",
    destination_sha256="e" * 64, spreadsheet_id="fixture-sheet", sheet_id=1,
    batch_id="fixture-batch", generation_id="fixture-generation", evaluation_id="fixture-eval",
    expires_at=DEADLINE, action="append_one",
)
EVIDENCE = pilot.PreparedPilotEvidence(
    source="lever", candidate_sha256="c"*64, receipt_sha256=pilot._digest(asdict(APPROVAL)),
    batch_id=APPROVAL.batch_id, generation_id=APPROVAL.generation_id, evaluation_id=APPROVAL.evaluation_id,
    brief_revision_id="operator-r1", brief_sha256="f"*64,
    published_at=NOW-timedelta(hours=2), verified_at=NOW-timedelta(minutes=1),
    proof_expires_at=NOW+timedelta(hours=1), observation_expires_at=NOW+timedelta(hours=1),
    request_age_hours=72, client_age_hours=72,
)
SCOPE = pilot.ProviderPilotScope(
    org_id="fixture-org", project_id="withered-sound-28731894", run_id="123",
    head_sha="a" * 40, approval_sha256="b" * 64, candidate_sha256="c" * 64,
    receipt_sha256=pilot._digest(asdict(APPROVAL)), binding_sha256="d" * 64,
    approved_at=NOW, deadline=DEADLINE, max_bytes=5_000_000,
    prepared_evidence_sha256=pilot._digest(asdict(EVIDENCE)), upstream_ip_sha256="f"*64, google_principal_sha256="a"*64,
)
FREE_PLAN = FreePlanObservation(SCOPE.org_id, NOW)
OBS = ProjectTransferObservation(
    SCOPE.org_id, SCOPE.project_id, datetime(2026, 12, 1, tzinfo=UTC),
    datetime(2027, 1, 1, tzinfo=UTC), NOW, NOW - timedelta(hours=2),
    4_700_000_000, 4_583_726_838,
)


def test_provider_report_is_currently_observed_but_not_strict_meter_proof():
    assert not OBS.fresh_metadata
    assert pilot._observation_valid(SCOPE, OBS, NOW)
    assert pilot._observation_valid(
        SCOPE, replace(OBS, used_bytes=4_645_000_000), NOW,
    )
    assert not pilot._observation_valid(
        SCOPE, replace(OBS, used_bytes=4_645_000_001), NOW,
    )


@pytest.mark.parametrize("changes", [
    {"provider_cap_bytes": 4_000_000_000},
    {"project_id": "different-project"},
    {"org_id": "different-org"},
    {"used_bytes": True},
    {"captured_at": NOW - timedelta(seconds=61)},
    {"captured_at": NOW + timedelta(seconds=1)},
])
def test_wrong_or_unsafe_provider_observation_held(changes):
    assert not pilot._observation_valid(SCOPE, replace(OBS, **changes), NOW)


def test_pilot_never_extends_into_january_or_increases_operation_limit():
    assert not pilot._scope_valid(replace(SCOPE, max_bytes=5_000_001), NOW)
    assert not pilot._scope_valid(replace(SCOPE, deadline=datetime(2027, 1, 1, tzinfo=UTC)), NOW)
    assert not pilot._scope_valid(replace(SCOPE, deadline=NOW + timedelta(minutes=11)), NOW)
    assert not pilot._scope_valid(SCOPE, datetime(2027, 1, 1, tzinfo=UTC))


def test_actual_approval_and_durable_consume_before_any_database_binding(monkeypatch):
    rows = types.ModuleType("psycopg.rows")
    rows.dict_row = lambda *_: None
    package = types.ModuleType("psycopg")
    package.rows = rows
    monkeypatch.setitem(sys.modules, "psycopg", package)
    monkeypatch.setitem(sys.modules, "psycopg.rows", rows)
    monkeypatch.setenv("JOBSIFT_NEON_TRANSFER_GUARD", "true")
    calls = []

    def observation(*_, **__):
        calls.append("meter")
        return OBS

    def consume(*_):
        calls.append("consume")

    def denied(*_, **__):
        pytest.fail("a held approval must never load or open a database")

    monkeypatch.setattr(pilot, "read_free_plan_observation", lambda *_, **__: (calls.append("plan"), FREE_PLAN)[1])
    monkeypatch.setattr(pilot, "read_project_transfer_observation", observation)
    args = {"scope": SCOPE, "approval": APPROVAL, "prepared_evidence": EVIDENCE, "clock": lambda: NOW, "authorize": lambda *_: False,
            "consume_once": consume, "meter_client": None, "meter_api_key": "fixture",
            "load_binding": denied, "dial": denied, "driver": denied}
    with pytest.raises(pilot.ProviderPilotHeld):
        pilot.release_provider_backed_pilot(**args)
    assert calls == []
    with pytest.raises(pilot.ProviderPilotHeld):
        pilot.release_provider_backed_pilot(**(args | {"authorize": lambda *_: True,
                                                        "approval": replace(APPROVAL, sheet_id=2)}))
    assert calls == []
    with pytest.raises(pilot.ProviderPilotHeld):
        pilot.release_provider_backed_pilot(**(args | {"authorize": lambda *_: True}))
    assert calls == ["plan", "meter", "consume"]
    calls.clear()
    # Each individual observation is fresh but a backwards clock between
    # observations would put the transfer observation before the plan read.
    monkeypatch.setattr(pilot, "read_project_transfer_observation", lambda *_, **__: replace(
        OBS, captured_at=NOW - timedelta(seconds=1)))
    with pytest.raises(pilot.ProviderPilotHeld):
        pilot.release_provider_backed_pilot(**(args | {"authorize": lambda *_: True}))
    assert calls == ["plan"]


def test_delayed_consent_cannot_load_database_after_snapshot_expiry(monkeypatch):
    rows = types.ModuleType("psycopg.rows")
    rows.dict_row = lambda *_: None
    package = types.ModuleType("psycopg")
    package.rows = rows
    monkeypatch.setitem(sys.modules, "psycopg", package)
    monkeypatch.setitem(sys.modules, "psycopg.rows", rows)
    monkeypatch.setenv("JOBSIFT_NEON_TRANSFER_GUARD", "true")
    moment = [NOW]
    monkeypatch.setattr(pilot, "read_free_plan_observation", lambda *_, **__: FREE_PLAN)
    monkeypatch.setattr(pilot, "read_project_transfer_observation", lambda *_, **__: OBS)

    def consume(*_):
        moment[0] = NOW + timedelta(seconds=61)
        return pilot.ConsumedProviderPilot(
            SCOPE, pilot._observation_digest(OBS, FREE_PLAN), moment[0],
            "c63962d6-0472-4aa9-a979-42b63314a2bc",
        )

    def denied(*_, **__):
        pytest.fail("expired observation cannot load or open database")

    with pytest.raises(pilot.ProviderPilotHeld):
        pilot.release_provider_backed_pilot(
            scope=SCOPE, approval=APPROVAL, prepared_evidence=EVIDENCE, clock=lambda: moment[0], authorize=lambda *_: True,
            consume_once=consume, meter_client=None, meter_api_key="fixture",
            load_binding=denied, dial=denied, driver=denied,
        )


def test_exact_candidate_digest_includes_proof_link_and_selected_identity():
    class Model(types.SimpleNamespace):
        def model_dump(self, *, mode):
            assert mode == "json"
            return {key: value for key, value in vars(self).items()
                    if isinstance(value, str)}

    proof = Model(job_id="job-one", source="lever", application_url="https://example.invalid/one")
    item = Model(representative_job_id="job-one", evidence_sha256="e" * 64)
    request = Model(
        evaluation_id=APPROVAL.evaluation_id, client_id=APPROVAL.client_id,
        destination_id=APPROVAL.destination_id, destination_config_sha256=APPROVAL.destination_sha256,
        employer_publication_proofs=(proof,), ashby_publication_proofs=None,
        requires_strong_posting_proof=lambda source: source == "lever",
    )
    batch = Model(status="prepared", batch_id=APPROVAL.batch_id, generation_id=APPROVAL.generation_id,
                  request=request, selected_count=1, items=(item,))
    approved_digest = pilot._candidate_digest(batch, APPROVAL)
    proof.application_url = "https://example.invalid/other"
    assert pilot._candidate_digest(batch, APPROVAL) != approved_digest
    batch.generation_id = "other-generation"
    with pytest.raises(pilot.ProviderPilotHeld):
        pilot._candidate_digest(batch, APPROVAL)


def test_free_plan_identity_and_capture_time_bound_to_pilot():
    assert pilot._free_plan_valid(SCOPE, FREE_PLAN, NOW)
    assert not pilot._free_plan_valid(SCOPE, replace(FREE_PLAN, org_id="foreign"), NOW)
    assert not pilot._free_plan_valid(SCOPE, FREE_PLAN, NOW + timedelta(seconds=61))
    assert pilot._observation_digest(OBS, FREE_PLAN) != pilot._observation_digest(
        OBS, replace(FREE_PLAN, captured_at=NOW + timedelta(seconds=1)))


@pytest.mark.parametrize('changes', [
    {'source': 'ashby'},
    {'generation_id': ''},
    {'published_at': NOW-timedelta(hours=73)},
    {'verified_at': NOW-timedelta(hours=6)},
    {'client_age_hours': 1},
    {'proof_expires_at': NOW+timedelta(minutes=1), 'observation_expires_at': NOW+timedelta(minutes=1)},
    {'observation_expires_at': NOW+timedelta(minutes=1)},
])
def test_prepared_generation_has_earliest_deadline_before_one_use_claim(changes):
    assert pilot._prepared_evidence_valid(SCOPE, APPROVAL, EVIDENCE, NOW)
    changed = replace(EVIDENCE, **changes)
    repinned = replace(SCOPE, prepared_evidence_sha256=pilot._digest(asdict(changed)))
    assert not pilot._prepared_evidence_valid(repinned, APPROVAL, changed, NOW)
    assert not pilot._prepared_evidence_valid(SCOPE, APPROVAL, changed, NOW)


def test_static_native_scope_cannot_reuse_managed_evidence_or_larger_cap():
    from job_scout.managed_receipt_release import StaticAutomaticReleaseApproval

    approval = StaticAutomaticReleaseApproval(
        **(asdict(APPROVAL) | {
            "client_id": "nicocipher", "destination_id": "primary-jobs",
            "profile_control_sha256": "a" * 64, "plan_id": "sample-plan",
            "brief_revision_id": "sample-revision", "brief_sha256": "f" * 64,
            "issued_at": NOW,
        }),
    )
    evidence = pilot.StaticPreparedPilotEvidence(
        **(asdict(EVIDENCE) | {"source": "gem", "brief_revision_id": "sample-revision",
                              "receipt_sha256": pilot._digest(asdict(approval))})
    )
    scope = replace(SCOPE, receipt_sha256=evidence.receipt_sha256,
                    prepared_evidence_sha256=pilot._digest(asdict(evidence)), max_bytes=1_000_000)
    assert pilot._prepared_evidence_valid(scope, approval, evidence, NOW)
    assert not pilot._prepared_evidence_valid(replace(scope, max_bytes=1_000_001), approval, evidence, NOW)
    assert not pilot._prepared_evidence_valid(scope, APPROVAL, evidence, NOW)
    assert not pilot._prepared_evidence_valid(scope, approval, EVIDENCE, NOW)
    assert not pilot._prepared_evidence_valid(scope, replace(approval, brief_sha256="e" * 64), evidence, NOW)


def test_direct_native_intent_is_exact_file_and_admitted_board(tmp_path, monkeypatch):
    import hashlib
    import json

    from test_strict_generation_scope_probe import brief

    from job_scout.delivery_profiles import delivery_profile_control_id
    from job_scout.domain.models import SearchBrief
    from job_scout.production_registry import ProductionSourceRegistry

    root = tmp_path / "config"
    plan_dir = root / "sourcing_plans"
    registry_dir = root / "source_registries"
    plan_dir.mkdir(parents=True)
    registry_dir.mkdir()
    source_brief = SearchBrief.model_validate(brief().model_dump(mode="json") | {
        "client_id": "nicocipher", "posting_freshness": {"max_age_hours": 72, "unknown_policy": "reject"},
    })
    brief_bytes = source_brief.model_dump_json().encode()
    (root / "search_briefs").mkdir()
    (root / "search_briefs" / "sample-revision.json").write_bytes(brief_bytes)
    (plan_dir / "plan.json").write_text(json.dumps({
        "plan_id": "sample-plan", "search_brief": "../search_briefs/sample-revision.json",
        "database": "unused.db", "csv": "unused.csv",
        "targets": [{"source": "ashby", "company": "Fixture", "board": "sample"}],
    }))
    registry = ProductionSourceRegistry.model_validate({
        "registry_id": "fixture", "target_universe_git_blob_sha": "a"*40,
        "health_manifest_sha256": "b"*64, "health_evidence_updated_at": NOW.isoformat(),
        "target_counts_by_source": {"ashby": 1},
        "targets": [{"target_identity": "ashby:sample", "source": "ashby",
                     "coordinates": {"board": "sample"}, "company_hint": "Fixture"}],
    })
    registry_bytes = registry.model_dump_json().encode()
    (registry_dir / "production_active_v1.json").write_bytes(registry_bytes)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("JOBSIFT_PLAN_DIR", str(plan_dir))
    approval = pilot.DirectNativePilotApproval(
        "nicocipher", delivery_profile_control_id("nicocipher", "primary-jobs"),
        "primary-jobs", "a"*64, "fixture-sheet", 17, "b"*64,
        "sample-plan", "sample-revision", hashlib.sha256(brief_bytes).hexdigest(),
        hashlib.sha256(registry_bytes).hexdigest(), "sample", NOW, DEADLINE,
    )
    scope = pilot.DirectNativePilotScope(
        "fixture", "withered-sound-28731894", "123", "a"*40, "b"*64,
        pilot._digest(asdict(approval)), "d"*64, NOW, DEADLINE, 1_000_000, "f"*64, "a"*64,
    )
    assert pilot._direct_intent_valid(scope, approval, NOW)
    assert not pilot._direct_intent_valid(replace(scope, max_bytes=1_000_001), approval, NOW)
    assert not pilot._direct_intent_valid(SCOPE, approval, NOW)
    for change in (
        {"board": "unapproved"}, {"client_id": "other"}, {"brief_sha256": "d"*64},
        {"registry_sha256": "c"*64}, {"action": "append_one"},
    ):
        wrong = replace(approval, **change)
        assert not pilot._direct_intent_valid(replace(scope, receipt_sha256=pilot._digest(asdict(wrong))), wrong, NOW)
