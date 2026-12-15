"""Disposable integration rehearsal; no provider or Sheets network calls."""

from datetime import UTC, datetime, timedelta

import httpx

from job_scout.collectors.greenhouse import GreenhouseCollector
from job_scout.domain.daily_batch import DailyBatchRequest
from job_scout.domain.models import CollectionStatus, MatchDecision, SearchBrief
from job_scout.export.batch_sheets import SHEET_COLUMNS, sheet_destination
from job_scout.matching.matcher import match_job
from job_scout.orchestration.daily_batch import finalize_daily_batch, prepare_daily_batch
from job_scout.production_registry import ProductionSourceRegistry
from job_scout.source_discovery import (
    SourceAdmissionProbe,
    candidate_from_url,
    overlay_admitted_targets,
)
from job_scout.storage import daily_batches as daily_storage
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.source_discovery import SourceDiscoveryStore
from job_scout.storage.sqlite import SQLiteRepository

NOW = datetime(2026, 12, 14, 17, tzinfo=UTC)
# Keep original public observation metadata; all payload text and posting
# controls below are synthetic, not scraped content or a live candidate file.
WITNESSES = (
    ("turnkeycareers", 4465190009, "Senior Platform Engineer", "2026-10-23T11:22:09-04:00"),
    ("keebo", 5470466008, "Senior Data Engineer", "2026-11-10T01:40:36-05:00"),
    ("caylent", 5973732004, "Forward Deployed Engineer", "2026-04-20T18:12:04-04:00"),
    ("coalition", 4762239005, "Senior Software Engineer, AI Automation", "2026-12-09T19:00:25-05:00"),
    ("datagrail", 8220120003, "Senior Software Engineer", "2026-12-02T12:13:33-05:00"),
)
UNKNOWN_ID = 9000000000001
FRESH_ID = 9000000000002
CLIENT = "offline_intake_fixture"


def hosted_post(slug, job_id):
    return f"https://job-boards.greenhouse.io/{slug}/jobs/{job_id}"


def fixture_row(slug, job_id, title, first_published, *, updated_at=None):
    return {
        "id": job_id,
        "title": title,
        "location": {"name": "Remote - United States"},
        "first_published": first_published,
        "updated_at": updated_at or first_published,
        "absolute_url": (
            f"https://www.coalitioninc.com/job-posting?gh_jid={job_id}"
            if slug == "coalition"
            else hosted_post(slug, job_id)
        ),
        "content": f"<p>Synthetic integration fixture {job_id}. Remote in the United States.</p>",
    }


class LostReplyFixture:
    def __init__(self):
        self.values = [SHEET_COLUMNS.copy()]
        self.append_calls = 0

    def read_rows(self, spreadsheet_id, tab):
        assert (spreadsheet_id, tab) == ("example123", "Sheet1")
        return [row.copy() for row in self.values]

    def append_rows(self, spreadsheet_id, tab, rows):
        assert (spreadsheet_id, tab) == ("example123", "Sheet1")
        self.append_calls += 1
        self.values.extend([row.copy() for row in rows])
        raise OSError("synthetic lost reply after the append")


def test_five_verified_greenhouse_coordinates_rehearse_intake_without_release_leaks(
    tmp_path, monkeypatch
):
    class FixtureTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz) if tz is not None else NOW.replace(tzinfo=None)

    monkeypatch.setattr(daily_storage, "datetime", FixtureTime)
    repo = SQLiteRepository(tmp_path / "offline-intake-fixture.sqlite3")
    inbox = SourceDiscoveryStore(repo)
    expected = {f"greenhouse:{slug}" for slug, *_ in WITNESSES}
    rows = {}
    for slug, job_id, title, original in WITNESSES:
        post_url = hosted_post(slug, job_id)
        candidate = candidate_from_url(post_url)
        assert candidate is not None and candidate["target_identity"] == f"greenhouse:{slug}"
        assert candidate_from_url(f"https://job-boards.greenhouse.io/{slug}") is None
        provenance = {
            "discovery_source": "offline-public-coordinate-fixture",
            "crawl_id": "fixture-2026-12-14",
            "query_id": "employer-verified-greenhouse",
            "captured_at": "20261214170000",
            "discovered_url": post_url,
            "observed_at": NOW,
        }
        assert inbox.observe_candidate(**candidate, **provenance) == (True, True)
        assert inbox.observe_candidate(**candidate, **provenance) == (False, False)
        rows[slug] = [
            fixture_row(
                slug, job_id, title, original,
                updated_at="2026-12-14T09:21:12-05:00" if slug == "turnkeycareers" else None,
            )
        ]
    assert candidate_from_url(rows["coalition"][0]["absolute_url"]) is None
    assert inbox.admitted_targets(now=NOW) == []
    rows["keebo"].append(fixture_row(
        "keebo", UNKNOWN_ID, "Synthetic Unknown Software Engineer", None, updated_at=NOW.isoformat()
    ))
    rows["datagrail"].append(fixture_row(
        "datagrail", FRESH_ID, "Synthetic Fresh Software Engineer", (NOW - timedelta(hours=1)).isoformat()
    ))

    call_log = []

    def fake_provider(request):
        assert request.method == "GET"
        assert request.url.host == "boards-api.greenhouse.io"
        prefix, slug, suffix = request.url.path.split("/")[-3:]
        assert (prefix, suffix) == ("boards", "jobs") and slug in rows
        mode = request.url.params["content"]
        assert mode in {"true", "false"}
        call_log.append((slug, mode))
        return httpx.Response(200, json={"jobs": rows[slug]})

    baseline = ProductionSourceRegistry(
        registry_id="empty-unchanged-offline-baseline",
        target_universe_git_blob_sha="a" * 40,
        health_manifest_sha256="a" * 64,
        health_evidence_updated_at=NOW.isoformat(),
        target_counts_by_source={},
        targets=[],
    )
    candidates = inbox.health_candidates(now=NOW, limit=5)
    assert {c["target_identity"] for c in candidates} == expected
    assert {c["health_selection_reason"] for c in candidates} == {"new_candidate"}

    with httpx.Client(transport=httpx.MockTransport(fake_provider)) as client:
        probe = SourceAdmissionProbe(client, delay_seconds=0, retries=0)
        evidence = [(c["target_identity"], NOW, probe.probe(c)) for c in candidates]
        assert all(result["classification"] == "active" for _, _, result in evidence)
        assert all(result["request_count"] == 1 for _, _, result in evidence)
        inbox.record_health_batch(evidence)
        inbox.record_health_batch(evidence)
        admitted, health = inbox.admitted_snapshot(now=NOW)
        assert {r["target_identity"] for r in health} == expected and len(health) == 5
        assert inbox.admitted_targets(now=NOW + timedelta(hours=49)) == []
        runtime, meta = overlay_admitted_targets(baseline, admitted)
        assert meta["dynamic_admitted_targets"] == len(runtime.targets) == 5
        assert baseline.targets == []
        collector = GreenhouseCollector(client)
        outcomes = [collector.collect(target.source_target()) for target in runtime.targets]

    assert len(call_log) == len(set(call_log)) == 10
    assert all(o.status is CollectionStatus.SUCCESS for o in outcomes)
    jobs = [job for outcome in outcomes for job in outcome.jobs]
    assert len(jobs) == 7
    indexed = {job.source_job_id: job for job in jobs}
    assert indexed[str(UNKNOWN_ID)].posted_at is None
    assert indexed["4465190009"].updated_at.date() == NOW.date()
    assert indexed["4465190009"].posted_at == datetime.fromisoformat(WITNESSES[0][3])
    assert "gh_jid=4762239005" in str(indexed["4762239005"].canonical_url)

    brief = SearchBrief(
        client_id=CLIENT,
        target_roles=["software engineer", "platform engineer", "data engineer", "forward deployed engineer"],
    )
    for job in jobs:
        match = match_job(job, brief)
        assert match.decision in {MatchDecision.STRONG_MATCH, MatchDecision.POSSIBLE_MATCH}
        repo.upsert_job(job)
        repo.save_match(match)
    ids = tuple(job.id for job in jobs)
    req = DailyBatchRequest(
        client_id=CLIENT,
        destination=sheet_destination("example123", "Sheet1"),
        idempotency_key="offline-intake-run",
        requested_quota=7,
        max_posting_age_hours=72,
        unknown_posting_age_policy="reject",
        freshness_evaluated_at=NOW,
        evidence_scope_id="offline-intake-fixture",
        evaluation_id="offline-intake-fixture",
        candidate_job_ids=ids,
        evidence_sha256=DailyBatchStore(repo).evidence_digest(CLIENT, ids),
        completeness="complete",
    )
    batch = prepare_daily_batch(repository=repo, request=req)
    assert batch.counts.stale_posting_suppressed_groups == len(WITNESSES)
    assert batch.counts.unknown_age_suppressed_groups == 1
    assert [item.representative_job_id for item in batch.items] == [indexed[str(FRESH_ID)].id]

    fake_sheet = LostReplyFixture()
    first = finalize_daily_batch(repository=repo, batch_id=batch.batch_id, sheets_gateway=fake_sheet)
    assert first.status == "failed"
    retry = finalize_daily_batch(repository=repo, batch_id=batch.batch_id, sheets_gateway=fake_sheet)
    assert retry.status == "delivered"
    assert fake_sheet.append_calls == 1
    assert len(fake_sheet.values) == 2
    assert fake_sheet.values[1][8] == indexed[str(FRESH_ID)].id
    after = prepare_daily_batch(
        repository=repo,
        request=req.model_copy(update={
            "idempotency_key": "offline-intake-rerun",
            "evidence_sha256": DailyBatchStore(repo).evidence_digest(CLIENT, ids),
        }),
    )
    assert after.selected_count == 0
