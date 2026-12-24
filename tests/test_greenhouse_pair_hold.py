"""Prospective exact pair conflict holds. No grouping union or fabricated historic origin."""
from datetime import timedelta

import httpx
import pytest
from test_daily_batch import NOW, finalize, prepare, request, seed

from job_scout.collectors.greenhouse import GreenhouseCollector
from job_scout.domain.models import SourceTarget
from job_scout.greenhouse_pair import CONFLICT, PAIR, official_pair
from job_scout.storage.sqlite import SQLiteRepository


def collect(*rows, board="acme"):
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"jobs": rows}))) as client:
        result = GreenhouseCollector(client).collect(SourceTarget(source="greenhouse", board_id=board, company="Acme", enabled=True))
    assert result.status.value == "success"
    return result.jobs


def observation(post, *, board="acme", internal=77, requisition="REQ-77"):
    return {
        "id": post, "title": "Software Engineer",
        "location": {"name": "Remote, United States"},
        "absolute_url": f"https://job-boards.greenhouse.io/{board}/jobs/{post}",
        "first_published": NOW.isoformat(),
        "internal_job_id": internal, "requisition_id": requisition,
        "content": f"<p>Develop distributed Python systems variant {post}.</p>" * 30,
    }


def batch(repo, tmp_path, jobs, *, key="new", client=None):
    args = {} if client is None else {"client_id": client}
    return prepare(repo, request(repo, tmp_path / "out.csv", jobs, quota=4,
                                 idempotency_key=key, max_jobs_per_employer_per_batch=4,
                                 **args))


def exercise_collision(repo, tmp_path):
    first, second, distinct, partial, reused_one = collect(
        observation(11), observation(12),
        observation(13, internal=88, requisition="REQ-88"),
        observation(14, internal=None), observation(15, requisition="REQ-99"),
    )
    other = collect(observation(11, board="other"), board="other")[0]
    jobs = [first, second, distinct, partial, reused_one, other]
    repo.upsert_jobs(jobs)
    seed(repo, jobs)
    assert first.raw_metadata[PAIR] == second.raw_metadata[PAIR] == official_pair(77, "REQ-77")
    assert PAIR not in partial.raw_metadata
    assert repo.delivery_group_id(first.id) != repo.delivery_group_id(second.id)
    assert batch(repo, tmp_path, jobs).selected_count == 4
    assert len(repo.select_deliveries(jobs, "client", "csv")) == 4


def test_exact_pair_holds_both_aliases_not_distinct_partial_or_other_board(tmp_path):
    exercise_collision(SQLiteRepository(tmp_path / "jobs.db"), tmp_path)


def exercise_sticky_and_final(repo, tmp_path):
    first = collect(observation(11))[0]
    seed(repo, [first])
    pending = batch(repo, tmp_path, [first])
    assert pending.selected_count == 1
    thin = collect(observation(11, internal=None))[0]
    repo.upsert_jobs([thin])
    assert thin.raw_metadata[PAIR] == first.raw_metadata[PAIR]
    alias = collect(observation(12))[0]
    seed(repo, [alias])
    assert batch(repo, tmp_path, [alias], key="alias").selected_count == 0
    assert finalize(repo, pending).status == "failed"
    assert not (tmp_path / "out.csv").exists()
    conflict = collect(observation(11, internal=100, requisition="CONFLICT"))[0]
    repo.upsert_jobs([conflict])
    assert conflict.raw_metadata[PAIR] == first.raw_metadata[PAIR]
    assert conflict.raw_metadata[CONFLICT] is True


def test_pair_sticky_and_late_alias_blocks_prepared_first_append(tmp_path):
    exercise_sticky_and_final(SQLiteRepository(tmp_path / "jobs.db"), tmp_path)


def exercise_delivered_group_witness(repo, tmp_path):
    first = collect(observation(11, internal=None))[0]
    # Pairless legacy sibling already delivered with exact same canonical URL.
    seed(repo, [first])
    repo.mark_exported(first.id, "client", "csv")
    witness = collect(observation(12))[0].model_copy(update={
        "canonical_url": first.canonical_url, "job_url": first.job_url,
    })
    seed(repo, [witness])
    assert repo.delivery_group_id(first.id) == repo.delivery_group_id(witness.id)
    repo.prune_stale_inventory(now=NOW + timedelta(days=4))
    new = collect(observation(13))[0]
    seed(repo, [new])
    with repo.connect() as c:
        row = c.execute("SELECT payload_json FROM jobs WHERE id=?", (witness.id,)).fetchone()
        assert row is not None and PAIR in row[0] and "variant 12" not in row[0]
    assert repo.select_deliveries([new], "other-client", "other-csv") == []


def test_pair_witness_survives_pruned_delivered_group(tmp_path):
    exercise_delivered_group_witness(SQLiteRepository(tmp_path / "jobs.db"), tmp_path)


@pytest.mark.parametrize("internal,requisition", [(True,"REQ"),(0,"REQ"),("77","REQ"),(77,None),(77,"  REQ"),(77,"REQ\n")])
def test_pair_requires_both_exact_official_types(internal, requisition):
    assert official_pair(internal, requisition) is None


def test_custom_employer_url_not_used_as_exact_pair_witness():
    row = observation(11) | {"absolute_url": "https://example.com/careers/role"}
    assert PAIR not in collect(row)[0].raw_metadata


def exercise_confirmed_sheet_recovery(repo):
    from test_client_sheet_destinations import FakeClientSheet, prepared, register

    from job_scout.orchestration.daily_batch import finalize_daily_batch

    sheet = FakeClientSheet()
    first = collect(observation(11))[0]
    destination = register(repo, sheet)
    pending = prepared(repo, destination, posting=first)
    assert pending.selected_count == 1
    args = {"repository": repo, "batch_id": pending.batch_id, "sheets_gateway": sheet,
            "expected_generation_id": pending.generation_id}
    sheet.uncertain = True
    assert finalize_daily_batch(**args).status == "failed"
    assert sheet.append_calls == 1 and len(sheet.values) == 2
    alias = collect(observation(12))[0]
    seed(repo, [alias])
    assert finalize_daily_batch(**args, reconcile_only=True, confirmed_existing_only=True).status == "delivered"
    assert sheet.append_calls == 1 and len(sheet.values) == 2
    assert repo.select_deliveries([alias], "peer", "csv") == []


def test_confirmed_sheet_after_image_recovers_despite_new_alias(tmp_path):
    exercise_confirmed_sheet_recovery(SQLiteRepository(tmp_path / "jobs.db"))


def test_stale_unexposed_pair_does_not_retain_unnecessary_full_or_compact_row(tmp_path):
    repo = SQLiteRepository(tmp_path / "jobs.db")
    first = collect(observation(11))[0]
    seed(repo, [first])
    repo.prune_stale_inventory(now=NOW + timedelta(days=4))
    with repo.connect() as c:
        assert c.execute("SELECT 1 FROM jobs WHERE id=?", (first.id,)).fetchone() is None


def test_conflicting_same_post_survives_compaction_without_exposure(tmp_path):
    repo = SQLiteRepository(tmp_path / "jobs.db")
    first = collect(observation(11))[0]
    seed(repo, [first])
    conflict = collect(observation(11, internal=88, requisition="REQ-88"))[0]
    repo.upsert_job(conflict)
    repo.prune_stale_inventory(now=NOW + timedelta(days=4))
    with repo.connect() as c:
        row = c.execute("SELECT payload_json FROM jobs WHERE id=?", (first.id,)).fetchone()
        assert row is not None and CONFLICT in row[0]
    thin = collect(observation(11, internal=None))[0]
    seed(repo, [thin])
    assert thin.raw_metadata[CONFLICT] is True
    assert repo.select_deliveries([thin], "client", "csv") == []


def exercise_group_witness_hold(repo, tmp_path):
    first, second = collect(observation(11), observation(12))
    generic = collect(observation(13, internal=None) | {"content": observation(11)["content"]})[0]
    distinct = collect(observation(14, internal=88, requisition="REQ-88"))[0]
    seed(repo, [first, second, generic, distinct])
    assert PAIR not in generic.raw_metadata
    assert repo.delivery_group_id(first.id) == repo.delivery_group_id(generic.id)
    assert repo.delivery_group_id(first.id) != repo.delivery_group_id(second.id)
    assert batch(repo, tmp_path, [generic], key="generic").selected_count == 0
    assert batch(repo, tmp_path, [first, second, generic, distinct], key="all").selected_count == 1
    assert repo.select_deliveries([generic], "peer", "other-csv") == []


def test_existing_same_board_pairless_sibling_cannot_bypass_known_group_hold(tmp_path):
    exercise_group_witness_hold(SQLiteRepository(tmp_path / "jobs.db"), tmp_path)


def exercise_late_group_witness_hold(repo):
    from test_client_sheet_destinations import FakeClientSheet, prepared, register

    from job_scout.orchestration.daily_batch import finalize_daily_batch

    first = collect(observation(11))[0]
    generic = collect(observation(13, internal=None) | {"content": observation(11)["content"]})[0]
    seed(repo, [first])
    sheet = FakeClientSheet()
    destination = register(repo, sheet)
    pending = prepared(repo, destination, posting=generic)
    assert pending.selected_count == 1
    second = collect(observation(12))[0]
    seed(repo, [second])
    result = finalize_daily_batch(repository=repo, batch_id=pending.batch_id, sheets_gateway=sheet)
    assert result.status == "failed"
    assert sheet.append_calls == 0 and len(sheet.values) == 1


def test_late_alias_holds_already_prepared_pairless_sibling(tmp_path):
    exercise_late_group_witness_hold(SQLiteRepository(tmp_path / "jobs.db"))


def test_pair_only_append_callback_clears_owned_unsent_journal(tmp_path, monkeypatch):
    from test_client_sheet_destinations import FakeClientSheet, prepared, register

    from job_scout import greenhouse_pair
    from job_scout.orchestration.daily_batch import finalize_daily_batch
    from job_scout.storage.daily_batches import DailyBatchStore

    repo = SQLiteRepository(tmp_path / "jobs.db")
    sheet = FakeClientSheet()
    posting = collect(observation(11))[0]
    pending = prepared(repo, register(repo, sheet), posting=posting)
    original = greenhouse_pair.pair_holds
    checks = []

    def hold_only_at_append(connection, jobs):
        checks.append(tuple(job.id for job in jobs))
        if len(checks) == 3:
            return {posting.id}
        return original(connection, jobs)

    monkeypatch.setattr(greenhouse_pair, "pair_holds", hold_only_at_append)
    result = finalize_daily_batch(repository=repo, batch_id=pending.batch_id, sheets_gateway=sheet)
    assert result.status == "failed"
    assert len(checks) == 3
    assert sheet.append_calls == 0
    assert DailyBatchStore(repo).export_journal(pending.batch_id) == (None, None)
