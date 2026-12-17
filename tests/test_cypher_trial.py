import sqlite3
from datetime import UTC, datetime
from types import SimpleNamespace as Obj

import httpx
import pytest

from job_scout.cypher_trial import (
    MeteredTransport,
    RegionalGateway,
    TrialBudget,
    require_transfer_guard,
)
from job_scout.export.batch_sheets import ClientSheetPublisher

BOOK = "test-workbook"
TABS = {"US": ("First", 10), "Europe": ("Second", 20)}
HEADER = ["Job Title", "Company Name", "Job Link", "Job Description", "Status", "Batch ID"]
LINK = "https://jobs.ashbyhq.com/Example/00000000-0000-4000-8000-000000000001"


class Copy:
    def __init__(self):
        import tempfile

        self.tmp = tempfile.TemporaryDirectory()
        self.budget = TrialBudget(self.tmp.name + "/trial")
        self.budget.start()
        self.tables = {tab: [HEADER.copy()] for tab, _ in TABS.values()}
        self.meta = [{"sheet_id": identifier, "title": tab} for tab, identifier in TABS.values()]

    def sheet_metadata(self, book):
        return self.meta

    def read_table_rows(self, book, tab):
        return self.tables[tab]

    def append_table_rows(self, book, tab, rows):
        self.tables[tab].extend(rows)


def publish(copy, region, url, marker):
    tab, sid = TABS[region]
    mapping = {name: name for name in HEADER}
    request = Obj(client_id="cypher", destination_id=region, destination_config_sha256="hash")
    destination = Obj(
        client_id="cypher",
        destination_id=region,
        config_sha256="hash",
        sheet_id=sid,
        tab_name=tab,
        spreadsheet_id=BOOK,
        header=tuple(HEADER),
        header_sha256="header",
        column_mapping=mapping,
    )
    result = Obj(
        request=request,
        items=[Obj(representative_job_id="example")],
        assembled_at=datetime.now(UTC),
        batch_id=marker,
    )
    publisher = ClientSheetPublisher(
        result,
        RegionalGateway(copy, region, book=BOOK, tabs=TABS, header=HEADER, budget=copy.budget),
        destination,
    )
    frozen = [
        {
            "Job Title": "Software Engineer",
            "Company Name": "Example",
            "Job Link": url,
            "Job Description": "Build applications.",
        }
    ]
    before, after = publisher.plan(frozen)
    publisher.publish(frozen, before, after)
    publisher.publish(frozen, before, after)


@pytest.mark.parametrize("first,second", [("Europe", "US"), ("US", "Europe")])
def test_publish_both_directions(first, second):
    copy = Copy()
    publish(copy, first, LINK, "batch1")
    with pytest.raises(ValueError, match="duplicate"):
        publish(copy, second, LINK + "/application?ref=test", "batch2")
    assert len(copy.tables[TABS[first][0]]) == 2
    assert copy.tables[TABS[second][0]] == [HEADER]


def test_route_drift():
    copy = Copy()
    copy.meta[1]["sheet_id"] = 123
    with pytest.raises(ValueError, match="identity"):
        publish(copy, "Europe", LINK, "x")
    assert copy.tables["First"] == [HEADER]


def test_quota(tmp_path):
    path = tmp_path / "ledger"
    budget = TrialBudget(path)
    budget.start()
    with pytest.raises(sqlite3.IntegrityError):
        TrialBudget(path).start()
    sent = []

    def handle(request):
        sent.append(request.url)
        return httpx.Response(429)

    for health, n in [(True, 8), (False, 1192)]:
        with httpx.Client(
            transport=MeteredTransport(budget, httpx.MockTransport(handle), health=health)
        ) as client:
            for _ in range(n):
                assert client.get("https://example.invalid").status_code == 429
            with pytest.raises(RuntimeError):
                client.get("https://example.invalid")
    assert len(sent) == 1200
    for _ in range(445):
        budget.debit(board=True)
    with pytest.raises(RuntimeError):
        budget.debit(board=True)
    with pytest.raises(RuntimeError, match="zero Neon"):
        require_transfer_guard()


def _hammer(path):
    budget = TrialBudget(path)
    sent = []

    def retry(request):
        sent.append(1)
        return httpx.Response(429)

    with httpx.Client(transport=MeteredTransport(budget, httpx.MockTransport(retry))) as client:
        for _ in range(400):
            try:
                client.get("https://example.invalid")
            except RuntimeError:
                break
    return len(sent)


def test_shared_cap_across_processes(tmp_path):
    from concurrent.futures import ProcessPoolExecutor

    path = tmp_path / "shared"
    budget = TrialBudget(path)
    budget.start()
    for _ in range(8):
        budget.debit(health=True)
    with ProcessPoolExecutor(max_workers=5) as pool:
        attempts = list(pool.map(_hammer, [path] * 5))
    assert sum(attempts) == 1192
    assert budget.counts() == (8, 1200, 8)


def _race(path, region):
    import time

    copy = Copy()
    copy.budget = TrialBudget(path)
    (path.parent / region).touch()
    deadline = time.monotonic() + 10
    while not all((path.parent / r).exists() for r in TABS):
        assert time.monotonic() < deadline
        time.sleep(0.001)
    try:
        publish(copy, region, LINK + ("/application" if region == "US" else ""), region)
    except ValueError as exc:
        assert "duplicate posting reservation" in str(exc)
    return len(copy.tables[TABS[region][0]]) - 1


def test_concurrent_publish_even_with_stale_reads(tmp_path):
    from concurrent.futures import ProcessPoolExecutor

    path = tmp_path / "shared"
    TrialBudget(path).start()
    with ProcessPoolExecutor(max_workers=2) as pool:
        attempts = [pool.submit(_race, path, r) for r in TABS]
        assert sorted(f.result() for f in attempts) == [0, 1]
    with pytest.raises(ValueError, match="duplicate posting reservation"):
        TrialBudget(path).claim([("ashby", LINK.split("/")[-1])], "other")


def test_five_board_runner_cannot_open_repository(tmp_path, monkeypatch):
    from test_ashby import raw_job

    from job_scout.cypher_trial import BOARDS, collect_isolated
    from job_scout.storage import factory

    def forbidden(*args, **kwargs):
        pytest.fail("unexpected production repository")

    monkeypatch.setattr(factory, "create_repository", forbidden)

    def respond(request):
        board = request.url.path.split("/")[-1]
        assert request.url.host == "api.ashbyhq.com" and board in BOARDS
        job = raw_job()
        for key in ["jobUrl", "applyUrl"]:
            job[key] = job[key].replace("/acme/", f"/{board}/")
        return httpx.Response(200, json={"jobs": [job]})

    monkeypatch.setattr(httpx, "HTTPTransport", lambda retries: httpx.MockTransport(respond))
    path = tmp_path / "shared"
    results = collect_isolated(path)
    assert [len(r.jobs) for r in results] == [1] * 5
    assert TrialBudget(path).counts() == (5, 5, 0)
    with pytest.raises(sqlite3.IntegrityError):
        collect_isolated(path)
