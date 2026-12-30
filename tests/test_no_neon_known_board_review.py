from datetime import UTC, datetime

import pytest

from job_scout.search_brief import load_search_brief
from validation.no_neon_discovery.board_history import BoardHistory
from validation.no_neon_discovery.known_board_review import known_catalog, run_known_review
from validation.no_neon_discovery.search import BRIEF, DEFAULT_REGISTRY
from validation.no_neon_discovery.source_cycle import BoardRead
from validation.no_neon_discovery.source_routes import CAP

NOW = datetime(2026, 12, 19, 17, tzinfo=UTC)


def test_existing_registry_and_controls_cover_exactly_ten_without_discovery(tmp_path):
    catalog, held = known_catalog(DEFAULT_REGISTRY)
    assert "ashby:deepgram" in held and "ashby:deepgram" not in catalog
    assert {source for source, _ in catalog.values()} == set(CAP)
    assert not {"gem", "workday"} & set(CAP)
    called = []

    def existing(active, brief, now):
        def reader(source):
            def check(identity, cap):
                assert active[identity][0] == source and CAP[source] == cap
                called.append(source)
                return BoardRead(1, "success")
            return check

        return {source: reader(source) for source in CAP}, CAP

    result = run_known_review(
        BoardHistory(tmp_path / "review.sqlite"), registry_path=DEFAULT_REGISTRY,
        brief=load_search_brief(BRIEF), now=NOW, run="snapshot-1", enabled=set(CAP),
        request_budget=sum(CAP.values()), make_readers=existing,
    )
    assert set(called) == set(CAP) and len(called) == 10
    assert result["requests"] == 10 and result["discovery_requests"] == 0
    assert result["links_published"] == 0 and not result["production_admission"]
    assert result["held_ambiguous_board_count"] == len(held)


def test_gem_or_workday_cannot_enter_known_board_rollout(tmp_path):
    for source in ("workday", "gem"):
        with pytest.raises(ValueError, match="scope"):
            run_known_review(
                BoardHistory(tmp_path / "review.sqlite"), registry_path=DEFAULT_REGISTRY,
                brief=load_search_brief(BRIEF), now=NOW, run=source, enabled={source},
                request_budget=1,
            )


def test_manual_entry_uses_fixed_ten_within_budget(monkeypatch, capsys):
    from validation.no_neon_discovery import known_board_review

    def local_fake(history, **kwargs):
        assert kwargs["enabled"] == set(CAP)
        assert kwargs["request_budget"] == sum(CAP.values())
        assert history.evidence(kwargs["now"]) == []
        return {"mode": "isolated_known_board_review", "links_published": 0}

    monkeypatch.setattr("sys.argv", ["known-board-review"])
    monkeypatch.setattr(known_board_review, "run_known_review", local_fake)
    known_board_review.main()
    assert '"links_published": 0' in capsys.readouterr().out
