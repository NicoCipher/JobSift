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
        result, RegionalGateway(copy, region, book=BOOK, tabs=TABS, header=HEADER), destination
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
