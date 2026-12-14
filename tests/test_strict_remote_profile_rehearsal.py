"""Disposable rehearsal of the strict attendance option through profile preparation."""

import json
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest

from job_scout import live_runner, profile_delivery_runner
from job_scout.domain.models import Job, MatchDecision, RemoteStatus
from job_scout.matching.matcher import match_job
from job_scout.operator_clients import brief_sha256
from job_scout.search_brief import load_search_brief
from job_scout.sourcing_plan import RecentInventorySnapshot
from job_scout.storage.sqlite import SQLiteRepository

PLAN_ID = "taiwo-software-remote-us-v2"
PLAN_PATH = Path("config/sourcing_plans") / "taiwo_software_remote_us_v2.json"
BRIEF_PATH = Path("config/search_briefs") / "taiwo_software_remote_us_v2.json"
REASON = "recurring in-person attendance is required or expected"


def _role(number, description):
    return Job(
        id=f"job-{number}",
        source="greenhouse",
        source_job_id=str(number),
        source_board_id="fixture-board",
        title="Backend Engineer",
        company="Fixture employer",
        description_text=description,
        job_url=f"https://example.com/jobs/{number}",
        canonical_url=f"https://example.com/jobs/{number}",
        location_text="Remote - US",
        remote_status=RemoteStatus.REMOTE,
        eligible_countries=["United States"],
        content_fingerprint=str(number),
    )


@pytest.mark.parametrize("authority", ["file", "managed"])
@pytest.mark.parametrize("enabled", [False, True])
def test_bound_strict_profile_prepares_against_the_effective_brief(
    tmp_path, monkeypatch, authority, enabled,
):
    old = load_search_brief(BRIEF_PATH).model_copy(update={"client_id": "fixture-client"})
    new = old.model_copy(deep=True)
    new.work_mode.reject_recurring_in_person_attendance = True
    expected_brief = new if enabled else old
    file_brief = expected_brief if authority == "file" else (old if enabled else new)
    fixture_brief = tmp_path / "strict-fixture.json"
    fixture_brief.write_text(file_brief.model_dump_json(), encoding="utf-8")
    plan_dir = tmp_path / "plans"
    plan_dir.mkdir()
    raw_plan = json.loads(PLAN_PATH.read_text(encoding="utf-8"))
    raw_plan["search_brief"] = "../strict-fixture.json"
    (plan_dir / PLAN_PATH.name).write_text(json.dumps(raw_plan), encoding="utf-8")

    profile = SimpleNamespace(
        client_id="fixture-client", destination_id="fixture-jobs", sourcing_plan_id=PLAN_ID,
        daily_quota=10, status="active", delivery_mode="review", timezone="UTC",
    )
    destination = SimpleNamespace(
        destination_id="fixture-jobs", logical_uri="client-sheet://fixture-jobs",
        config_sha256="a" * 64, status="ready",
    )
    managed = SimpleNamespace(
        client_id=profile.client_id, destination_id=profile.destination_id,
        sourcing_plan_id=PLAN_ID, brief=expected_brief,
        brief_revision=2 if enabled else 1, brief_sha256=brief_sha256(expected_brief),
    )
    operator_records = (managed,) if authority == "managed" else ()
    store = SimpleNamespace(
        get=lambda *_: profile, active=lambda: (profile,),
        delivered_today=lambda *_: 0, reconcile_destination_sheet=lambda *_, **__: {},
    )
    monkeypatch.delenv("TURSO_DATABASE_URL", raising=False)
    monkeypatch.delenv("TURSO_AUTH_TOKEN", raising=False)
    repository = SQLiteRepository(tmp_path / "fixture.sqlite")
    monkeypatch.setattr(profile_delivery_runner, "create_repository", lambda _: repository)
    monkeypatch.setattr(profile_delivery_runner, "ClientDeliveryProfileStore", lambda _: store)
    monkeypatch.setattr(profile_delivery_runner, "OperatorClientStore", lambda _: SimpleNamespace(
        list=lambda: operator_records,
    ))
    monkeypatch.setattr(profile_delivery_runner, "GoogleSheetsGateway", object)
    monkeypatch.setattr(live_runner, "ClientDeliveryProfileStore", lambda _: store)
    monkeypatch.setattr(live_runner, "ClientSheetDestinationStore", lambda _: SimpleNamespace(
        get=lambda *_: destination,
    ))
    monkeypatch.setattr(live_runner, "DailyBatchStore", lambda _: SimpleNamespace(
        evidence_digest=lambda *_, **__: "b" * 64,
    ))
    monkeypatch.setattr(live_runner, "_unresolved_batch", lambda *_, **__: None)
    monkeypatch.setattr(live_runner, "_batch_by_idempotency", lambda *_, **__: None)
    monkeypatch.setattr(live_runner, "_batch_payload", lambda *_, **kwargs: {
        "action": kwargs["action"],
    })
    monkeypatch.setattr(live_runner, "finalize_daily_batch", lambda **_: pytest.fail(
        "a fresh review-only rehearsal may not reach release",
    ))
    # One employer is deliberate: acceptance of its optional/no-attendance job
    # may not inherit the rejection reason from another opening at that employer.
    jobs = (
        _role(1, "We hold quarterly in-person planning sessions. Attendance at these sessions is required."),
        _role(2, "You must report to our Boston office every month."),
        _role(3, "Quarterly in-person planning sessions are mandatory and evening activities are optional."),
        _role(4, "Our quarterly on-site gatherings are optional."),
        _role(5, "There are no required quarterly in-person team sessions."),
        _role(6, "An on-site final interview is required once during hiring."),
        _role(7, "Mandatory quarterly in-person working sessions with optional evening activities."),
        _role(8, "You must join office hours from your home office every month."),
        _role(9, "We hold quarterly in-person planning sessions. Attendance at these sessions is optional."),
        _role(10, "We hold quarterly in-person sessions. You must attend these sessions only if you volunteer."),
        _role(11, "We hold quarterly in-person meetings. Attendance at these meetings is required for volunteers only."),
        _role(12, "Build APIs and improve service reliability with the platform team."),
    )
    now = datetime(2026, 12, 14, tzinfo=UTC)
    repository.upsert_jobs(jobs)
    snapshot = RecentInventorySnapshot(evaluated_at=now, retention_hours=72, jobs=jobs)
    monkeypatch.setattr(profile_delivery_runner, "load_recent_inventory_snapshot", lambda **_: snapshot)
    evaluated = {}
    prepared = []

    real_evaluate = live_runner.evaluate_recent_inventory

    def evaluate_recent_inventory(*, brief, match_scope_id, **kwargs):
        assert kwargs["snapshot"] is snapshot
        results = {j.id: match_job(j, brief) for j in jobs}
        evaluated.update(scope=match_scope_id, brief=brief, matches=results)
        return real_evaluate(brief=brief, match_scope_id=match_scope_id, **kwargs)

    def prepare_daily_batch(*, request, **_):
        prepared.append(request)
        return SimpleNamespace(selected_count=1)

    monkeypatch.setattr(live_runner, "evaluate_recent_inventory", evaluate_recent_inventory)
    monkeypatch.setattr(live_runner, "prepare_daily_batch", prepare_daily_batch)

    result = profile_delivery_runner.run_active_profiles(
        database_path=tmp_path / "fixture.sqlite",
        plan_dir=plan_dir,
        reports_dir=tmp_path / "report",
    )
    assert result[0]["action"] == "prepared"
    assert evaluated["brief"] == expected_brief
    expected_sha = (
        brief_sha256(expected_brief) if authority == "managed"
        else sha256(fixture_brief.read_bytes()).hexdigest()
    )
    assert brief_sha256(old) != brief_sha256(new)
    assert prepared[0].brief_sha256 == expected_sha == evaluated["scope"]
    assert prepared[0].match_scope_id == expected_sha
    assert prepared[0].brief_revision_id == (
        f"operator-r{2 if enabled else 1}" if authority == "managed" else "strict-fixture"
    )
    excluded = {1, 2, 3, 7} if enabled else set()
    assert set(prepared[0].candidate_job_ids) == {
        f"job-{number}" for number in range(1, 13) if number not in excluded
    }
    matches = evaluated["matches"]
    for number in (1, 2, 3, 7):
        match = matches[f"job-{number}"]
        if enabled:
            assert match.decision is MatchDecision.REJECT
            assert match.rejection_reasons == [REASON]
        else:
            assert match.decision in {MatchDecision.STRONG_MATCH, MatchDecision.POSSIBLE_MATCH}
    for number in (4, 5, 6, 8, 9, 10, 11, 12):
        assert matches[f"job-{number}"].decision in {
            MatchDecision.STRONG_MATCH, MatchDecision.POSSIBLE_MATCH,
        }
