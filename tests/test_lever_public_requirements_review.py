"""No-network coverage of Lever's official, separate public requirements list."""

import sqlite3
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest

from job_scout.collectors.lever import LeverCollector
from job_scout.delivery_destinations import ClientSheetDestinationStore
from job_scout.delivery_profiles import ClientDeliveryProfileStore, delivery_profile_control_id
from job_scout.domain.daily_batch import BatchConflict, DailyBatchRequest
from job_scout.domain.models import (
    CollectionStatus,
    Job,
    LeverTargetConfig,
    MatchDecision,
    SearchBrief,
    SourceTarget,
)
from job_scout.matching.attendance import LEVER_PUBLIC_ATTENDANCE_KEY
from job_scout.matching.lever_requirements_review import review_lever_public_requirements
from job_scout.matching.matcher import match_job
from job_scout.orchestration.daily_batch import prepare_daily_batch
from job_scout.review_snapshot import review_snapshot
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.sqlite import SQLiteRepository, compatible_row_factory

_BODY = "Fully remote within the United States. Build backend APIs."
_REQUIRED = "You must report to our Boston office every quarter."
_CLIENT = "fixture-attendance"
_RESOURCE = "fixture-jobs"
_UUID = "8bb6399b-4300-47e7-a488-eaa7ba05d25d"
_URL = f"https://jobs.lever.co/fixturecompany/{_UUID}"
_REASON = "recurring in-person attendance is required or expected"


class MemoryRepository(SQLiteRepository):
    @contextmanager
    def connect(self):
        with closing(sqlite3.connect(self.path, uri=True)) as connection:
            connection.row_factory = compatible_row_factory
            connection.execute("PRAGMA foreign_keys = ON")
            with connection:
                yield connection


@pytest.fixture
def repository(monkeypatch):
    monkeypatch.delenv("TURSO_DATABASE_URL", raising=False)
    monkeypatch.delenv("TURSO_AUTH_TOKEN", raising=False)
    uri = f"file:{uuid4().hex}?mode=memory&cache=shared"
    with closing(sqlite3.connect(uri, uri=True)):
        yield MemoryRepository(uri)


class NoSendDestination:
    def read_rows(self, spreadsheet_id, tab):
        assert (spreadsheet_id, tab) == ("fixture123", "Jobs")
        return [["Role", "Link"]]

    def sheet_metadata(self, spreadsheet_id):
        assert spreadsheet_id == "fixture123"
        return [{"sheet_id": 1, "title": "Jobs"}]


def _collect(*, now, row_update, enabled):
    raw = {
        "id": _UUID, "text": "Backend Software Engineer", "hostedUrl": _URL,
        "applyUrl": f"{_URL}/apply", "descriptionPlain": _BODY, "country": "US",
        "workplaceType": "remote", "categories": {"location": "Remote, United States"},
        "createdAt": int((now - timedelta(hours=1)).timestamp() * 1000),
    }
    raw.update(row_update)
    config = LeverTargetConfig(instance="global", site="fixturecompany")
    target = SourceTarget(
        board_id=config.board_id, company="Fixture Company", employer_id="fixturecompany",
        lever=config,
    )
    requests = []

    def respond(request):
        requests.append(request)
        assert request.method == "GET"
        assert request.url.host == "api.lever.co"
        assert request.url.path == "/v0/postings/fixturecompany"
        assert request.url.params["mode"] == "json"
        return httpx.Response(200, json=[raw])

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        result = LeverCollector(
            client, delay=0, capture_public_requirements=enabled,
        ).collect(target)
    assert result.status is CollectionStatus.SUCCESS
    assert len(requests) == 1 and len(result.jobs) == 1
    return result.jobs[0]


def _brief(*, strict):
    return SearchBrief(
        client_id=_CLIENT, target_roles=["Software Engineer"],
        target_market={"countries": ["United States"], "intent": "must", "unknown_policy": "reject"},
        work_mode={
            "modes": ["remote"], "intent": "must", "unknown_policy": "reject",
            "reject_recurring_in_person_attendance": strict,
        },
    )


def _list(content, heading="Requirements"):
    return {"lists": [{"text": heading, "content": f"<li>{content}</li>"}]}


@pytest.mark.parametrize(
    ("provider_row", "excluded"),
    [
        (_list(_REQUIRED), True),
        (_list(_REQUIRED, "Benefits"), False),
        (_list("Our quarterly in-person team sessions are optional."), False),
        (_list("We require one on-site interview only."), False),
        (_list("You must travel quarterly for on-site client engagements."), False),
        (_list("Can you report to our Boston office each quarter?"), False),
        (_list("Answer yes or no: You must report to our Boston office every quarter."), False),
        ({"applicationQuestions": [{"label": _REQUIRED}], "candidateAnswer": _REQUIRED}, False),
        ({"lists": "malformed"}, False),
        ({"lists": [{"text": "Requirements", "content": "<script><li>"
            + _REQUIRED + "</li></script>"}]}, False),
        (_list(_REQUIRED) | {"applyUrl": f"https://jobs.eu.lever.co/fixturecompany/{_UUID}/apply"}, False),
        (_list(_REQUIRED) | {"hostedUrl": f"https://jobs.lever.co/another/{_UUID}"}, False),
    ],
)
def test_only_public_bound_recurring_required_lists_exclude_strict_remote(
    repository, provider_row, excluded,
):
    now = datetime.now(UTC)
    default = _collect(now=now, row_update=provider_row, enabled=False)
    assert LEVER_PUBLIC_ATTENDANCE_KEY not in default.raw_metadata
    assert match_job(default, _brief(strict=True)).decision is not MatchDecision.REJECT

    brief = _brief(strict=True)
    repository.upsert_job(default)
    old_match, old_scope = review_lever_public_requirements(default, brief)
    assert old_match.decision is not MatchDecision.REJECT
    repository.save_scoped_match(old_match, old_scope)

    job = _collect(now=now, row_update=provider_row, enabled=True)
    assert job.description_text == default.description_text == _BODY
    assert job.posted_at == default.posted_at
    assert job.id == default.id
    repository.upsert_job(job)
    with repository.connect() as connection:
        row = connection.execute("SELECT payload_json FROM jobs WHERE id=?", (job.id,)).fetchone()
    persisted = Job.model_validate_json(row["payload_json"])
    assert (persisted.content_fingerprint != default.content_fingerprint) is excluded
    assert (persisted.raw_metadata.get(LEVER_PUBLIC_ATTENDANCE_KEY) is True) is excluded
    assert match_job(persisted, brief).decision is not MatchDecision.REJECT
    unscoped, _ = review_lever_public_requirements(persisted, _brief(strict=False))
    assert unscoped.decision is not MatchDecision.REJECT
    match, scope = review_lever_public_requirements(persisted, brief)
    assert (scope != old_scope) is excluded
    assert (_REASON in match.rejection_reasons) is excluded
    if excluded:
        # The stale permissible match still exists, but this exact new scope
        # cannot read it instead of evaluating the changed requirements.
        with pytest.raises(BatchConflict, match="missing authoritative posting/match"):
            DailyBatchStore(repository).evidence_digest(_CLIENT, (job.id,), match_scope_id=scope)

    repository.save_scoped_match(match, scope)
    destination = ClientSheetDestinationStore(repository).register_google_sheet(
        client_id=_CLIENT, destination_id=_RESOURCE, display_name="Fixture review",
        spreadsheet="fixture123", tab_name="Jobs", gateway=NoSendDestination(),
        column_mapping={"Job Title": "Role", "Job Link": "Link"},
    )
    ClientDeliveryProfileStore(repository).upsert(
        client_id=_CLIENT, destination_id=_RESOURCE, sourcing_plan_id="fixture-plan",
        daily_quota=1, status="active", delivery_mode="review", timezone="UTC",
    )
    prepared = prepare_daily_batch(
        repository=repository,
        request=DailyBatchRequest(
            client_id=_CLIENT, destination=destination.logical_uri, destination_id=_RESOURCE,
            destination_config_sha256=destination.config_sha256, idempotency_key="fixture-only",
            requested_quota=1, max_posting_age_hours=72, unknown_posting_age_policy="reject",
            freshness_evaluated_at=now, evidence_scope_id="fixture-scope",
            evaluation_id="fixture-eval", candidate_job_ids=(job.id,), completeness="complete",
            match_scope_id=scope,
            evidence_sha256=DailyBatchStore(repository).evidence_digest(
                _CLIENT, (job.id,), match_scope_id=scope,
            ),
        ),
    )
    review = review_snapshot(
        repository, profile_id=delivery_profile_control_id(_CLIENT, _RESOURCE),
        batch_id=prepared.batch_id,
    )
    assert prepared.selected_count == review["selected_count"] == int(not excluded)
    assert len(review["items"]) == int(not excluded)
