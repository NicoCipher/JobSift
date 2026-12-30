"""Synthetic exact employer observations; no captured live payload is implied."""
from datetime import timedelta, timezone

import httpx
import pytest
from test_headcountlabs_verify import NOW, US_BRIEF
from test_workable_private_review import PAYLOAD, URL

from job_scout.domain.models import SourceTarget
from job_scout.workable_publication_observation import prepare_workable_publication

TARGET = SourceTarget(source="workable", board_id="flosum", company="Flosum")
WIDGET = "https://apply.workable.com/api/v1/widget/accounts/flosum"
DETAIL = "https://apply.workable.com/api/v2/accounts/flosum/jobs/WORKABLE001"


def observe(*, row=None, detail=None, page=None, publication_age=1, widget_url=WIDGET,
            detail_url=DETAIL, page_url=URL, posting_url=URL, target=TARGET, brief=US_BRIEF, observation_age=0):
    instant = NOW - timedelta(hours=publication_age)
    day = instant.date().isoformat()
    widget = {
        "shortcode": "WORKABLE001", "title": "Senior Software Engineer",
        "created_at": day, "published_on": day, "employment_type": "Full-time",
        "locations": PAYLOAD["locations"],
    }
    payload = {**PAYLOAD, "published": instant.isoformat(), **(detail or {})}
    html = page if page is not None else f'<main><a href="{URL}/apply">Apply now</a></main>'
    return prepare_workable_publication(
        target=target, posting_url=posting_url, widget_response_url=widget_url,
        widget_row={**widget, **(row or {})}, brief=brief, now=NOW,
        widget_observed_at=NOW-timedelta(hours=observation_age), detail_observed_at=NOW, vacancy_observed_at=NOW,
        detail_response=httpx.Response(200, json=payload, request=httpx.Request("GET", detail_url)),
        vacancy_response=httpx.Response(200, text=html, headers={"content-type": "text/html"},
                                        request=httpx.Request("GET", page_url)),
    )


@pytest.mark.parametrize("hours", [1, 26, 48, 72])
def test_synthetic_observed_publication_and_exact_anchor_await_shared_proof(hours):
    result = observe(publication_age=hours)
    assert result.status == "candidate_awaiting_shared_proof"
    job = result.candidate
    assert job is not None
    assert job.posted_at == NOW - timedelta(hours=hours)
    assert str(job.canonical_url) == URL
    assert str(job.apply_url) == URL + "/apply"
    assert job.raw_metadata["accepting_application_verified"] is False
    assert job.raw_metadata["publication_observation_only"] is True


@pytest.mark.parametrize("kwargs", [
    {"observation_age": 7},
    {"observation_age": -1},
    {"publication_age": 72.01},
    {"publication_age": -1},
    {"detail": {"published": NOW.isoformat().split("+")[0]}},
    {"detail": {"published": NOW.date().isoformat()}},
    {"detail": {"published": None}},
    {"detail": {"published_on": "2020-01-01"}},
    {"detail": {"created_at": "2020-01-01"}},
    {"row": {"created_at": "2020-01-01"}},
    {"row": {"published_on": None}},
    {"detail": {"state": "archived"}},
    {"detail": {"isInternal": True}},
    {"detail": {"shortcode": "WORKABLE002"}},
    {"detail": {"workplace": "hybrid"}},
    {"detail": {"remote": False}},
    {"row": {"telecommuting": False}},
    {"detail": {"published_on": (NOW - timedelta(minutes=30)).isoformat()}},
    {"detail": {"locations": [{"countryCode": "US", "country": "Canada", "hidden": False}]}},
    {"detail": {"locations": [{"countryCode": "BR", "country": "Brazil", "hidden": False}]}},
    {"row": {"title": "Payroll Supervisor"}, "detail": {"title": "Payroll Supervisor"}},
    {"detail": {"requirements": ""}},
    {"widget_url": WIDGET.replace("flosum", "foreign")},
    {"detail_url": DETAIL.replace("flosum", "foreign")},
    {"page_url": URL.replace("flosum", "foreign")},
    {"posting_url": "https://apply.workable.com/j/WORKABLE001/apply"},
    {"page": "<p>Apply now</p>"},
    {"page": "x" * (2 * 1024 * 1024 + 1)},
    {"page": f'<a style="visibility: collapse" href="{URL}/apply">Apply now</a>'},
    {"page": f'<template><a href="{URL}/apply">Apply now</a></template>'},
    {"page": f'<a href="{URL.replace("flosum", "foreign")}/apply">Apply now</a>'},
    {"page": f'<a href="{URL}">Apply now</a>'},
    {"page": f'<a href="{URL}/apply">Apply now</a><a href="{URL.replace("flosum", "foreign")}/apply">Apply now</a>'},
    {"page": f'<base href="https://example.invalid/"><a href="{URL}/apply">Apply now</a>'},
])
def test_unproven_or_negative_observation_does_not_prepare_candidate(kwargs):
    result = observe(**kwargs)
    assert result.candidate is None
    assert result.status != "candidate_awaiting_shared_proof"


def test_fresh_detail_timestamp_is_not_inferred_from_edit_or_index_date():
    result = observe(
        publication_age=96,
        detail={"updatedAt": NOW.isoformat(), "postedOn": "today", "first_seen_at": NOW.isoformat()},
    )
    assert result.status == "rejected_freshness"
    assert result.candidate is None

def test_offset_publication_agrees_with_widget_utc_day():
    result = observe(detail={"published": (NOW - timedelta(hours=1)).astimezone(
        timezone(timedelta(hours=-8))
    ).isoformat()})
    assert result.candidate is not None
    assert result.candidate.posted_at == NOW - timedelta(hours=1)
