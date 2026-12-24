"""Documented synthetic Recruitee XML shape, independent exact page+form proof."""
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from test_ashby_publication_proof import repo  # noqa: F401
from test_headcountlabs_verify import NOW, _hcl_record
from test_mixed_publication_preparation import REAL_CLIENT, mixed_setup
from test_recruitee_publication_proof import APPLY, BOARD, FORM, URL, html
from test_workable_private_review import KEY

from job_scout import headcountlabs, source_discovery
from job_scout.orchestration.daily_batch import finalize_daily_batch
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.sqlite import SQLiteRepository

FEED = f"https://{BOARD}.recruitee.com/api/feeds/offers.xml"


@pytest.mark.parametrize("scenario", ["good", "same_post", "wrong_company", "wrong_offer", "stale", "hybrid", "duplicate", "closed_form"])
def test_scoped_direct_recruitee_xml_through_shared_entrypoint(repo, monkeypatch, tmp_path, scenario):  # noqa: F811
    brief, sheet, dest, grant = mixed_setup(repo, monkeypatch, tmp_path, eu=True, cap=7)
    grant = replace(grant, provider_boards=(("recruitee", frozenset({BOARD})),), board_discovery_enabled=True)
    company = "99" if scenario == "wrong_company" else "131599"
    offer = "777" if scenario == "wrong_offer" else "2886556"
    hybrid = "true" if scenario == "hybrid" else "false"
    row = (f"<job><reference>offer-synthetic:{offer}</reference><company_id>{company}</company_id>"
           f"<title>Full-Stack Software Engineer</title><remote>true</remote><hybrid>{hybrid}</hybrid>"
           f"<url>{URL}</url><posted>2026-12-22T07:00:00+00:00</posted></job>")
    feed = "<jobs>" + row * (2 if scenario == "duplicate" else 1) + "</jobs>"
    record = _hcl_record("indexed-rec", URL, "recruitee", country="PL", source_posting_id="2886556", title="Full-Stack Software Engineer")
    calls = []

    def respond(req):
        calls.append(str(req.url))
        assert req.method == "GET"
        if str(req.url) == FEED:
            return httpx.Response(200, text=feed)
        if str(req.url) in {URL, APPLY}:
            if str(req.url) == APPLY and scenario == "closed_form":
                return httpx.Response(410)
            return httpx.Response(200, text=html(day="2026-12-01" if scenario == "stale" else "2026-12-21",
                extra=FORM if str(req.url) == APPLY else ""), headers={"content-type": "text/html"})
        assert req.url.host == "api.headcountlabs.com"
        if req.url.path == "/v1/usage/analytics":
            return httpx.Response(200, json={"data": []})
        if req.url.path == "/v1/jobs/count":
            return httpx.Response(200, json={"count": 1 if scenario == "same_post" else 0})
        assert req.url.path == "/v1/jobs" and scenario == "same_post"
        return httpx.Response(200, json={"data": [record], "next_cursor": None})

    monkeypatch.setattr(source_discovery.httpx, "Client", lambda **kw: REAL_CLIENT(transport=httpx.MockTransport(respond), **kw))
    monkeypatch.setattr(source_discovery, "create_repository", lambda _: repo)

    def runner(*args, **kwargs):
        return headcountlabs.HeadcountLabsDiscovery(*args, **kwargs, us_brief=None, delay_seconds=0, clock=lambda: NOW)

    report = source_discovery.run_once(database=Path(repo.path), base_registry_path=Path("config/source_registries/production_active_v1.json"),
        output=tmp_path/"report.json", max_health_checks=28, enable_headcountlabs=True, now=NOW,
        headcountlabs_factory=runner, discovery_factory=lambda *_a, **_k: type("NoCC", (), {"discover": lambda self, **_: {}})(),
        deferred_review_binding=(grant.client_id, grant.profile_id, KEY), publication_preparation_grant=grant)
    provider_calls = [url for url in calls if "recruitee.com" in url]
    expected = 1 if scenario in {"good", "same_post"} else 0
    assert report["headcountlabs"]["recruitee_publication_prepared"] == expected, provider_calls
    assert sheet.append_calls == 0
    if expected:
        assert provider_calls == ([URL, APPLY, FEED] if scenario == "same_post" else [FEED, URL, APPLY])
        independent = SQLiteRepository(repo.path, initialized_only=True)
        batch = DailyBatchStore(independent).recover_unresolved(brief.client_id,dest.logical_uri)
        assert batch.selected_count == 1
        assert finalize_daily_batch(repository=independent,batch_id=batch.batch_id,sheets_gateway=sheet).status == "delivered"
        assert sheet.append_calls == 1
    elif scenario in {"hybrid", "duplicate"}:
        assert provider_calls == [FEED]
    elif scenario in {"wrong_company", "wrong_offer", "stale"}:
        assert provider_calls == [FEED, URL]
    else:
        assert provider_calls == [FEED, URL, APPLY]
