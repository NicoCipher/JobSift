from datetime import UTC, datetime, timedelta

import httpx
import pytest

from job_scout.domain.models import Job, SourceTarget
from job_scout.posting_freshness import OriginalPublicationProof
from job_scout.production_registry import ProductionTarget
from job_scout.search_brief import load_search_brief
from validation.no_neon_discovery.board_handoff import export_history, restore_history
from validation.no_neon_discovery.board_history import BoardHistory
from validation.no_neon_discovery.europe import EUROPE_BOARD_URLS
from validation.no_neon_discovery.search import BRIEF, collect_review
from validation.no_neon_discovery.source_cycle import DiscoveryRead, run_source_cycle
from validation.no_neon_discovery.source_routes import CORE, existing_readers

NOW = datetime(2026, 12, 19, 16, tzinfo=UTC)
BRIEF_VALUE = load_search_brief(BRIEF)


def _greenhouse(board):
    return ProductionTarget(
        source="greenhouse", target_identity=f"greenhouse:{board}",
        coordinates={"board": board}, company_hint=board,
    )


def test_discover_collect_with_existing_greenhouse_and_rank_on_fresh_runner(tmp_path):
    history = BoardHistory(tmp_path / "first.sqlite")
    a, z = _greenhouse("a-unproven"), _greenhouse("z-productive")
    catalog = {r.target_identity: (r.source, r) for r in (a, z)}
    called = []

    def core(route, brief, now):
        board = route.coordinates["board"]

        def serve(request):
            called.append(board)
            payload = {"jobs": [{
                "id": 101, "title": "Software Engineer",
                "absolute_url": f"https://job-boards.greenhouse.io/{board}/jobs/101",
                "location": {"name": "Remote, United States"},
                "first_published": NOW.isoformat(),
                "content": "Build software in a fully remote United States role.",
            }]}
            return httpx.Response(200, json=payload)

        return collect_review(route, brief, now, lambda: httpx.MockTransport(serve))

    # Independent fixture proof, not copied from the board feed's advertised date.
    url = "https://job-boards.greenhouse.io/z-productive/jobs/101"
    verified = Job(
        id="verified-101", source="greenhouse", source_job_id="101", source_board_id="z-productive",
        title="Software Engineer", company="Fixture", description_text="Build backend software.",
        job_url=url, apply_url=url, canonical_url=url, location_text="Remote, United States",
        country="United States", eligible_countries={"United States"}, remote_status="remote",
        content_fingerprint="fixture-v1",
    )
    proof = OriginalPublicationProof(
        job_id=verified.id, source=verified.source, board=verified.source_board_id,
        provider_posting_id=verified.source_job_id, canonical_url=url,
        content_fingerprint=verified.content_fingerprint, authority="greenhouse_direct_first_published",
        evidence_ref="synthetic:exact-first-publication", original_at=NOW, verified_at=NOW,
    )

    def verified_inputs(identity):
        return (
            ([verified], {verified.id: proof}, {verified.id})
            if identity == z.target_identity else ([], {}, set())
        )

    def cycle(history, now, run, *, discover_boards, cap):
        readers, cost = existing_readers(
            catalog, BRIEF_VALUE, now, core=core, verified_inputs=verified_inputs,
        )
        return run_source_cycle(
            history, run=run, now=now, discover=discover_boards,
            sources={key: value[0] for key, value in catalog.items()},
            readers=readers, per_board_request_cost=cost, provider_caps={"greenhouse": cap},
            total_requests=cap + 1, discovery_requests=1,
        )

    first = cycle(history, NOW, "one", discover_boards=lambda cap: DiscoveryRead(
        1, "success", (a.target_identity, z.target_identity),
    ), cap=2)
    assert first["requests"] == 3 and first["links_published"] == 0
    assert not first["production_admission"]
    restored = restore_history(export_history(history, as_of=NOW), tmp_path / "next.sqlite", now=NOW)
    second = cycle(
        restored, NOW + timedelta(hours=1), "two",
        discover_boards=lambda cap: DiscoveryRead(1, "failed"), cap=1,
    )
    assert second["boards"][0]["board"] == z.target_identity
    assert called == ["a-unproven", "z-productive", "z-productive"]
    with pytest.raises(ValueError, match="already"):
        cycle(restored, NOW + timedelta(hours=1), "two", discover_boards=lambda cap: None, cap=1)
    assert len(called) == 3


def test_routes_cover_exactly_the_ten_without_creating_new_collectors():
    def core_target(source):
        if source == "lever":
            return ProductionTarget(
                source=source, target_identity="lever:global:fixture",
                coordinates={"instance": "global", "site": "fixture"}, company_hint="fixture",
            )
        board = "methods" if source == "workable" else "fixture"
        return ProductionTarget(
            source=source, target_identity=f"{source}:{board}",
            coordinates={"board": board}, company_hint="fixture",
        )

    catalog = {x.target_identity: (x.source, x) for x in map(core_target, CORE)}
    catalog.update({f"{x}:fixture": (x, SourceTarget(board_id="fixture", company="fixture"))
                    for x in ("pinpoint", "breezy")})
    catalog.update({f"{x}:{httpx.URL(url).host}": (x, url) for x, url in EUROPE_BOARD_URLS.items()})
    used = []

    def response(source):
        used.append(source)
        return {"status": "success", "requests": 1, "review_only": [{"date": "advertised"}]}

    readers, caps = existing_readers(
        catalog, BRIEF_VALUE, NOW, core=lambda route, *_: response(route.source),
        optional=lambda source, *_, **_kw: response(source),
        europe=lambda source, *_, **_kw: response(source),
    )
    assert len(readers) == 10
    for identity, (source, _) in catalog.items():
        assert readers[source](identity, caps[source]).verified == ()
    assert set(used) == set(readers)
    assert "workday" not in used and "gem" not in used


def test_single_slot_provider_does_not_starve_new_companies():
    from validation.no_neon_discovery.board_plan import BoardEvidence, plan_by_provider

    observed = [
        BoardEvidence("ashby:established", "ashby", NOW, False, 3, 1),
        BoardEvidence("ashby:explore", "ashby", NOW, True, 0, 0),
    ]
    result = [
        plan_by_provider(observed, NOW + timedelta(days=i), provider_caps={"ashby": 1},
                         global_cap=1)["ashby"][0].identity
        for i in range(4)
    ]
    assert result.count("ashby:explore") == 1
    assert result.count("ashby:established") == 3
