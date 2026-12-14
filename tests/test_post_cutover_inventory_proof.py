"""Exercise the real fan-in/store with only mocked collectors and disposable SQLite."""

from dataclasses import replace
from datetime import datetime, timedelta

import pytest
from test_shard_fanin import NOW, _job, _registry

from job_scout.domain.models import CollectionResult, CollectionStatus
from job_scout.inventory_refresh import build_refresh_plan
from job_scout.shard_collection import collect_shard
from job_scout.shard_fanin import persist_shard_artifacts
from job_scout.storage.inventory_runs import InventoryRunStore
from job_scout.storage.sqlite import SQLiteRepository
from validation.post_cutover_inventory_v1.proof import (
    ApprovedReference,
    CommittedSnapshot,
    Consumed,
    CutoverRequest,
    TargetObservation,
    candidate_receipt,
    report_digest,
)

COHORT = 25
TARGET = "greenhouse:a"
JOB = "job-a"


@pytest.fixture
def repository(tmp_path, monkeypatch):
    # A preexisting environment must not turn this disposable fixture remote.
    monkeypatch.delenv("TURSO_DATABASE_URL", raising=False)
    monkeypatch.delenv("TURSO_AUTH_TOKEN", raising=False)
    return SQLiteRepository(tmp_path / "post-cutover.sqlite")


def _snapshot(repository, run_id, targets):
    store = InventoryRunStore(repository)
    receipt = store.get(run_id)
    assert receipt is not None
    with repository.connect() as connection:
        observations = tuple(TargetObservation(
            row["target_identity"], row["source"], datetime.fromisoformat(row["started_at"]),
            datetime.fromisoformat(row["completed_at"]), row["status"], row["normalized_jobs"],
        ) for row in connection.execute(
            "SELECT * FROM inventory_target_observations WHERE run_id=? ORDER BY target_identity",
            (run_id,),
        ).fetchall())
    members = tuple((target, job) for target in targets for job in store.target_job_ids(run_id, target))
    assert set(store.job_ids(run_id)) == {job for _, job in members}
    return CommittedSnapshot(receipt, observations, members)


def _seal(inputs, **changes):
    inputs = inputs | changes
    reference = ApprovedReference(
        "synthetic-reviewed-refresh-ref",
        inputs["request"].digest(),
        report_digest(inputs["report"]),
    )
    return inputs | {"reference": reference, "approved_reference_sha256": reference.digest()}


def _persist(repository, inputs, **changes):
    opts = {
        "registry": inputs["registry"],
        "manifest": inputs["manifest"],
        "artifacts": list(inputs["artifacts"]),
        "now": lambda: NOW + timedelta(minutes=2),
    }
    return persist_shard_artifacts(repository=repository, **(opts | changes))


def _run(repository, *, cohort=COHORT, start_offset=1, target_offset=None, status="success"):
    plan, registry, manifest = build_refresh_plan(
        registry=_registry(), cohort=cohort,
        limits={"greenhouse": 2}, shards={"greenhouse": 2},
    )
    assert plan.refresh_registry_id == registry.registry_id

    class SyntheticCollector:
        def __init__(self, source):
            self.source = source

        def collect(self, target):
            result = CollectionStatus.SUCCESS
            if status == "partial" and target.board_id == "b":
                result = CollectionStatus.PARTIAL
            elif status == "failure":
                result = CollectionStatus.NETWORK_FAILURE
            jobs = [_job(target)] if result is not CollectionStatus.NETWORK_FAILURE else []
            return CollectionResult(
                source=self.source, target=target, status=result, jobs=jobs,
                errors=[] if result is CollectionStatus.SUCCESS else ["synthetic source error"],
                raw_postings_received=len(jobs),
            )

    artifacts = []
    for shard in manifest.shards:
        # Both shards finish after cutoff, even when one actually started before it.
        is_requested_target = shard.target_identities == [TARGET]
        offset = start_offset if is_requested_target else 1
        observed_start = target_offset if is_requested_target and target_offset is not None else offset
        stamps = iter(NOW + timedelta(seconds=s) for s in (offset, observed_start, 3, 4))
        artifacts.append(collect_shard(
            registry=registry, manifest=manifest, shard_id=shard.shard_id,
            collector_factory=SyntheticCollector, now=lambda stamps=stamps: next(stamps), monotonic=lambda: 0,
        ))
    inputs = {"registry": registry, "manifest": manifest, "artifacts": tuple(artifacts)}
    report = _persist(repository, inputs)
    targets = tuple(target.target_identity for target in registry.targets)
    request = CutoverRequest(
        "synthetic-request-first", "fixture-client", "fixture-destination",
        "fixture-cutover", cohort, NOW, NOW + timedelta(minutes=15),
        plan.refresh_registry_sha256, plan.shard_manifest_sha256, targets,
    )
    return _seal(inputs, request=request, report=report, consumed=Consumed(),
                 committed=_snapshot(repository, report.run_id, targets),
                 now=NOW + timedelta(minutes=3), target=TARGET, job_id=JOB)


def test_exact_authorized_completed_fan_in_binds_each_committed_candidate(repository):
    inputs = _run(repository)
    first = candidate_receipt(**inputs)
    other = candidate_receipt(**(inputs | {"target": "greenhouse:b", "job_id": "job-b"}))
    assert len(first) == len(other) == 64
    assert first != other
    assert candidate_receipt(**inputs) == first
    with pytest.raises(ValueError, match="candidate provenance"):
        candidate_receipt(**(inputs | {"target": "greenhouse:b", "job_id": JOB}))


@pytest.mark.parametrize("field", ["client_id", "destination_id", "request_id", "cutover_id"])
def test_candidate_cannot_borrow_another_request_or_destination_reference(repository, field):
    inputs = _run(repository)
    swapped = replace(inputs["request"], **{field: "different-approved-scope"})
    with pytest.raises(ValueError, match="independent request/reference"):
        candidate_receipt(**(inputs | {"request": swapped}))


@pytest.mark.parametrize("field", [
    "reference", "approved_reference_sha256", "report", "committed", "consumed",
])
def test_missing_provenance_never_opens_first_review(repository, field):
    inputs = _run(repository)
    with pytest.raises(ValueError, match="independent request/reference"):
        candidate_receipt(**(inputs | {field: None}))


@pytest.mark.parametrize("offset", [-1, 0])
def test_persisted_after_cutoff_is_not_proof_collection_started_after(repository, offset):
    inputs = _run(repository, start_offset=offset)
    assert inputs["report"].persisted_at > NOW
    assert inputs["report"].collection_completed_at > NOW
    with pytest.raises(ValueError, match="started inside"):
        candidate_receipt(**inputs)


def test_target_start_must_also_be_inside_its_post_cutover_shard(repository):
    inputs = _run(repository, target_offset=-1)
    assert inputs["report"].collection_started_at > NOW
    assert inputs["committed"].run.status == "success"
    with pytest.raises(ValueError, match="outside the authoritative time window"):
        candidate_receipt(**inputs)


@pytest.mark.parametrize("status", ["partial", "failure"])
def test_committed_but_incomplete_native_fan_in_is_held(repository, status):
    inputs = _run(repository, status=status)
    assert inputs["committed"].run.status == status
    with pytest.raises(ValueError, match="complete committed success"):
        candidate_receipt(**inputs)


def test_true_native_replay_and_rekeyed_artifact_attempt_do_not_count(repository):
    inputs = _run(repository)
    first = inputs["report"]
    replay = _persist(repository, inputs)
    assert replay.run_id == first.run_id and replay.replayed
    with pytest.raises(ValueError, match="previous attempt or replay"):
        candidate_receipt(**_seal(inputs, report=replay))

    same_artifact_new_id = _persist(repository, inputs, payload_retention_hours=72)
    assert same_artifact_new_id.run_id != first.run_id
    assert same_artifact_new_id.artifact_set_sha256 == first.artifact_set_sha256
    assert not same_artifact_new_id.replayed
    new_request = replace(inputs["request"], retention_hours=72)
    committed = _snapshot(repository, same_artifact_new_id.run_id, new_request.approved_targets)
    rebound = _seal(inputs, report=same_artifact_new_id, committed=committed, request=new_request)
    assert candidate_receipt(**rebound) != candidate_receipt(**inputs)
    spent = Consumed(artifact_sets=frozenset({first.artifact_set_sha256}))
    with pytest.raises(ValueError, match="previous attempt or replay"):
        candidate_receipt(**(rebound | {"consumed": spent}))


@pytest.mark.parametrize("lookup", [
    ("request_ids", "request", "request_id"),
    ("reference_ids", "reference", "reference_id"),
    ("run_ids", "report", "run_id"),
])
def test_previous_approved_attempt_cannot_reopen_first_review(repository, lookup):
    values = _run(repository)
    field, part, attribute = lookup
    known_id = getattr(values[part], attribute)
    spent = Consumed(**{field: frozenset({known_id})})
    with pytest.raises(ValueError, match="previous attempt or replay"):
        candidate_receipt(**(values | {"consumed": spent}))


def test_missing_shard_and_missing_durable_membership_fail_closed(repository):
    inputs = _run(repository)
    with pytest.raises(ValueError, match="artifact set is incomplete"):
        candidate_receipt(**(inputs | {"artifacts": inputs["artifacts"][:-1]}))
    store = InventoryRunStore(repository)
    store.prune_memberships(retention_hours=1, evaluated_at=NOW + timedelta(hours=3))
    stale_snapshot = _snapshot(repository, inputs["report"].run_id, inputs["request"].approved_targets)
    assert stale_snapshot.run.membership_count == 2 and not stale_snapshot.memberships
    with pytest.raises(ValueError, match="candidate provenance"):
        candidate_receipt(**(inputs | {"committed": stale_snapshot}))


def test_new_evaluation_or_prior_cohort_cannot_substitute_for_exact_run(repository):
    prior = _run(repository, cohort=COHORT - 1)
    current = _run(repository)
    with pytest.raises(ValueError, match="committed run"):
        candidate_receipt(**(current | {"committed": prior["committed"]}))
    past_scope = replace(current["request"], cohort=COHORT - 1)
    with pytest.raises(ValueError, match="authorized cohort"):
        candidate_receipt(**_seal(current, request=past_scope))
    with pytest.raises(ValueError, match="started inside"):
        candidate_receipt(**(current | {"now": NOW + timedelta(hours=1)}))


def test_a_success_label_without_native_fan_in_cannot_make_a_receipt(repository):
    inputs = _run(repository)
    first = inputs["report"]
    store = InventoryRunStore(repository)
    store.create(run_id="plain-success", plan_id=first.inventory_plan_id,
                 started_at=first.collection_started_at)
    store.finish(run_id="plain-success", status="success", completed_at=first.persisted_at)
    row = _snapshot(repository, "plain-success", inputs["request"].approved_targets)
    report_lookalike = first.model_copy(update={"run_id": "plain-success"})
    with pytest.raises(ValueError, match="native artifact/policy identity"):
        candidate_receipt(**_seal(inputs, report=report_lookalike, committed=row))
