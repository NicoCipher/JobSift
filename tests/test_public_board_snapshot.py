import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from job_scout import public_board_snapshot as boards
from job_scout.source_discovery import CommonCrawlDiscovery, DiscoveryQuery


@pytest.fixture
def local(monkeypatch):
    monkeypatch.setenv("JOBSIFT_PERSISTENCE_BACKEND", "sqlite")
    monkeypatch.setenv("JOBSIFT_NEON_TRANSFER_GUARD", "true")
    for key in (
        "HEADCOUNTLABS_API_KEY",
        "NEON_DATABASE_URL",
        "JOBSIFT_DELIVERY_DSN",
        "TURSO_DATABASE_URL",
    ):
        monkeypatch.delenv(key, raising=False)


def test_disposable_discovery_rotates_and_exports_only_healthy_targets(
    local, monkeypatch, tmp_path
):
    pages = []
    clock = datetime(2026, 12, 1, tzinfo=UTC)

    def request(req):
        if req.url.host == "api.smartrecruiters.com":
            return httpx.Response(
                200,
                json={"offset": 0, "limit": 1, "totalFound": 23, "content": [{"id": "posting"}]},
            )
        assert req.url.host == "index.commoncrawl.org"
        if req.url.path == "/collinfo.json":
            return httpx.Response(
                200,
                json=[
                    {
                        "id": "CC-MAIN-2026-39",
                        "cdx-api": "https://index.commoncrawl.org/CC-MAIN-2026-39-index",
                    }
                ],
            )
        if req.url.params.get("showNumPages"):
            return httpx.Response(200, json={"pages": 2})
        pages.append(req.url.params["page"])
        return httpx.Response(
            200,
            text=json.dumps(
                {
                    "url": "https://jobs.smartrecruiters.com/Fixture/744000148862459-software-engineer",
                    "timestamp": "20261003120000",
                    "status": "200",
                    "mime": "text/html",
                }
            )
            + "\n",
        )

    factory = httpx.Client
    monkeypatch.setattr(
        httpx, "Client", lambda **kw: factory(transport=httpx.MockTransport(request), **kw)
    )
    monkeypatch.setattr(boards, "utc_now", lambda: clock)

    def discovery(*args, **kwargs):
        kwargs.update(
            queries=(DiscoveryQuery("smartrecruiters", "jobs.smartrecruiters.com/*"),),
            delay_seconds=0,
        )
        return CommonCrawlDiscovery(*args, **kwargs)

    monkeypatch.setattr(boards, "CommonCrawlDiscovery", discovery)
    for i in range(2):
        output = tmp_path / str(i)
        boards.snapshot(output)
        data = json.loads((output / "boards.json").read_text())
        assert len(data["targets"]) == len(data["health"]) == 1
        assert data["targets"][0]["target_identity"] == data["health"][0]["target_identity"]
        assert data["targets"][0]["source"] == "smartrecruiters"
        clock += timedelta(hours=8)
    assert sorted(pages) == ["0", "1"]


@pytest.mark.parametrize(
    "name,value",
    [
        ("JOBSIFT_PERSISTENCE_BACKEND", "postgres"),
        ("NEON_DATABASE_URL", "fixture"),
        ("HEADCOUNTLABS_API_KEY", "fixture"),
        ("JOBSIFT_NEON_TRANSFER_GUARD", "false"),
    ],
)
def test_discovery_denies_persistent_or_keyed_runtime(local, monkeypatch, tmp_path, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(RuntimeError, match="isolated"):
        boards.snapshot(tmp_path / "out")
    assert not (tmp_path / "out").exists()


def test_schedule_requires_approved_head_and_no_credentials():
    workflow = Path(".github/workflows/live-source-discovery.yml").read_text()
    legacy, public = workflow.split("  public-board-discovery:")
    gate = legacy.split("  discover-and-admit:\n    if: ${{ !(")[1].split(") }}")[0]
    assert "vars.JOBSIFT_BOARD_DISCOVERY_HEAD == github.sha" in gate
    assert "github.event_name == 'schedule'" in gate
    assert gate + " && github.run_attempt == 1" in public
    assert "secrets." not in public and "persist-credentials: false" in public
    assert "path: source-discovery-result/boards.json" in public


@pytest.mark.parametrize("status", ["partial", "failed", "skipped"])
def test_no_snapshot_for_incomplete_discovery(local, monkeypatch, tmp_path, status):
    monkeypatch.setattr(boards, "run_once", lambda **kw: {"discovery": {"status": status}})
    with pytest.raises(RuntimeError, match="Incomplete"):
        boards.snapshot(tmp_path / "out")
    assert not (tmp_path / "out" / "boards.json").exists()
