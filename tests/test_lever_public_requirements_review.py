"""Exercise the real Lever collector and shared matcher, without network or writes."""

from datetime import UTC, datetime, timedelta

import httpx
import pytest

from job_scout.collectors.lever import LeverCollector
from job_scout.domain.models import (
    CollectionStatus,
    Job,
    LeverTargetConfig,
    MatchDecision,
    SearchBrief,
    SourceTarget,
)
from job_scout.matching.attendance import LEVER_PUBLIC_ATTENDANCE_KEY
from job_scout.matching.matcher import match_job

_REQUIRED = "You must report to our Boston office every quarter."
_ID = "8bb6399b-4300-47e7-a488-eaa7ba05d25d"
_NOW = datetime(2026, 12, 20, 12, tzinfo=UTC)


def _collect(sections, *, instance="global", **overrides):
    host = "jobs.lever.co" if instance == "global" else "jobs.eu.lever.co"
    url = f"https://{host}/fixturecompany/{_ID}"
    posting = {
        "id": _ID, "text": "Backend Software Engineer", "hostedUrl": url,
        "applyUrl": f"{url}/apply", "country": "US", "workplaceType": "remote",
        "descriptionPlain": "Fully remote in the United States. Build and maintain backend APIs.",
        "categories": {"location": "Remote, United States"},
        "createdAt": int((_NOW - timedelta(hours=1)).timestamp() * 1000),
        "lists": sections,
    } | overrides
    calls = []

    def serve(request):
        calls.append(request)
        return httpx.Response(200, json=[posting])

    with httpx.Client(transport=httpx.MockTransport(serve)) as client:
        result = LeverCollector(client, delay=0).collect(
            SourceTarget(
                board_id=f"{instance}:fixturecompany", company="Synthetic Example",
                lever=LeverTargetConfig(instance=instance, site="fixturecompany"),
            )
        )
    assert result.status is CollectionStatus.SUCCESS, result.errors
    assert len(calls) == 1 and calls[0].method == "GET"
    return result.jobs[0]


def _brief(*, opt_in=True):
    return SearchBrief(
        client_id="lever-fixture", target_roles=["Software Engineer"],
        work_mode={
            "intent": "must", "modes": ["remote"], "reject_recurring_in_person_attendance": opt_in,
        },
    )


def _sections(text, heading="Requirements"):
    return [{"text": heading, "content": f"<ul><li>{text}</li></ul>"}]


@pytest.mark.parametrize("instance", ["global", "eu"])
def test_exact_lever_requirement_blocks_only_opted_in_remote_matching(instance):
    without = _collect([], instance=instance)
    with_requirement = _collect(_sections(_REQUIRED), instance=instance)
    assert with_requirement.description_text == without.description_text
    assert with_requirement.posted_at == without.posted_at
    assert with_requirement.content_fingerprint != without.content_fingerprint
    assert with_requirement.raw_metadata[LEVER_PUBLIC_ATTENDANCE_KEY] is True
    assert _REQUIRED not in with_requirement.model_dump_json()
    restored = Job.model_validate_json(with_requirement.model_dump_json())
    assert "recurring in-person attendance is required or expected" in match_job(
        restored, _brief()
    ).rejection_reasons
    for accepted_job, brief in ((restored, _brief(opt_in=False)), (without, _brief())):
        assert match_job(accepted_job, brief).decision in {
            MatchDecision.STRONG_MATCH, MatchDecision.POSSIBLE_MATCH,
        }


@pytest.mark.parametrize("sections", [
    _sections(_REQUIRED, "Benefits"),
    _sections("Can you attend mandatory quarterly in-person meetings?"),
    _sections("You must attend weekly in-person meetings or join remotely."),
    _sections("Optional annual in-person meetings."),
    _sections('You must attend weekly in-person meetings. <a href="/anything">Required</a>'),
    _sections(_REQUIRED) * 17,
])
def test_other_unbound_or_inconclusive_statements_are_not_held(sections):
    job = _collect(sections)
    assert LEVER_PUBLIC_ATTENDANCE_KEY not in job.raw_metadata
    assert match_job(job, _brief()).decision in {MatchDecision.STRONG_MATCH, MatchDecision.POSSIBLE_MATCH}


def test_wrong_posting_application_cannot_supply_attendance_marker():
    job = _collect(_sections(_REQUIRED), applyUrl=f"https://jobs.lever.co/other-company/{_ID}/apply")
    assert LEVER_PUBLIC_ATTENDANCE_KEY not in job.raw_metadata
    # A copied negative flag is not sufficient if the bound URLs no longer agree.
    wrong = job.model_copy(update={"raw_metadata": {LEVER_PUBLIC_ATTENDANCE_KEY: True}})
    assert match_job(wrong, _brief()).decision in {MatchDecision.STRONG_MATCH, MatchDecision.POSSIBLE_MATCH}
