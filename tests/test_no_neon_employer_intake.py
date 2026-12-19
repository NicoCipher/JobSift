from datetime import UTC, datetime

import httpx
import pytest

from job_scout.production_registry import ProductionTarget
from job_scout.search_brief import load_search_brief
from validation.no_neon_discovery.board_handoff import export_history, restore_history
from validation.no_neon_discovery.board_history import BoardHistory
from validation.no_neon_discovery.employer_intake import (
    EmployerPage,
    inspect_employer_page,
    run_with_employer_intake,
)
from validation.no_neon_discovery.search import BRIEF, collect_review
from validation.no_neon_discovery.source_routes import existing_readers

NOW = datetime(2026, 12, 19, 17, tzinfo=UTC)
PAGE = EmployerPage("New employer", "fixture.example", "https://fixture.example/careers")
NEW = "https://job-boards.greenhouse.io/new-company"


def test_new_board_missing_from_catalog_gets_one_capped_check_and_restores(tmp_path):
    history = BoardHistory(tmp_path / "first.sqlite")
    called = []

    def employer_http(request):
        called.append(str(request.url))
        return httpx.Response(
            200, text=f'<a href="{NEW}">Jobs</a>',
            headers={"Content-Type": "text/html"},
        )

    def collector_http(request):
        called.append(str(request.url))
        return httpx.Response(200, json={"jobs": []})

    def routes(catalog, brief, now):
        return existing_readers(
            catalog, brief, now,
            core=lambda target, *_: collect_review(
                target, brief, now, lambda: httpx.MockTransport(collector_http),
            ),
        )

    def run(db, client, catalog):
        return run_with_employer_intake(
            db, page=PAGE, http=client, brief=load_search_brief(BRIEF), now=NOW,
            run="first", catalog=catalog, budget=2, provider_caps={"greenhouse": 1},
            make_readers=routes,
        )

    with httpx.Client(transport=httpx.MockTransport(employer_http)) as client:
        result, catalog = run(history, client, {})
        assert result["requests"] == 2 and not result["production_admission"]
        assert result["boards"] == [{
            "board": "greenhouse:new-company", "status": "success", "requests": 1,
            "verified_observed": 0,
        }]
        assert [str(x) for x in called] == [
            PAGE.careers_url, "https://boards-api.greenhouse.io/v1/boards/new-company/jobs?content=true",
        ]
        # A clean runner receives only compact history and the reviewed route catalog.
        snapshot = export_history(history, as_of=NOW)
        clean = restore_history(snapshot, tmp_path / "clean.sqlite", now=NOW)
        restored_route = ProductionTarget.model_validate_json(catalog["greenhouse:new-company"][1].model_dump_json())
        assert restored_route.target_identity == clean.evidence(NOW)[0].identity
        assert clean.evidence(NOW)[0].verified_recent_unique == 0
        with pytest.raises(ValueError, match="already"):
            run(clean, client, catalog)
    assert len(called) == 2


@pytest.mark.parametrize("hrefs", [
    ["https://jobs.lever.co/privacy"],
    ["https://job-boards.greenhouse.io.other.example/new-company"],
    [NEW, "https://jobs.ashbyhq.com/elsewhere"],
])
def test_generic_lookalike_and_ambiguous_employer_links_never_create_routes(hrefs):
    body = "".join(f'<a href="{href}">Careers</a>' for href in hrefs)
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(
        200, text=body, headers={"Content-Type": "text/html"},
    ))) as client:
        result = inspect_employer_page(PAGE, client=client)
    assert result.route is None
    assert result.requests == 1
