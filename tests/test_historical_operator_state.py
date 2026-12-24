from __future__ import annotations

import zipfile
from dataclasses import dataclass
from xml.sax.saxutils import escape, quoteattr

import pytest

from job_scout.domain.models import CollectionResult, Job, SearchBrief, SourceTarget
from job_scout.history import (
    HistoricalBlacklistEvidence,
    HistoricalRecord,
    explicit_blacklist_evidence,
    historical_records,
    operator_status,
    source_identity,
)
from job_scout.orchestration.pipeline import run_pipeline
from job_scout.storage.sqlite import SQLiteRepository


def record(url: str, status: str = "unknown", **changes: object) -> HistoricalRecord:
    source, board, posting = source_identity(url)
    values = {
        "original_url": url,
        "normalized_url": url.split("?")[0].rstrip("/"),
        "source": source,
        "source_board_id": board,
        "source_job_id": posting,
        "title": "Support Engineer",
        "company": "Acme",
        "operator_status": status,
        "source_sheet": "History",
        "source_row": 2,
    }
    values.update(changes)
    return HistoricalRecord(**values)


def job(
    number: str,
    *,
    source: str = "greenhouse",
    board: str = "acme",
    url: str | None = None,
    title: str = "Support Engineer",
    company: str = "Acme",
) -> Job:
    canonical = url or f"https://example.com/jobs/{number}"
    return Job(
        id=f"job-{source}-{board}-{number}",
        source=source,
        source_board_id=board,
        source_job_id=number,
        title=title,
        company=company,
        description_text="Troubleshoot customer systems and investigate Linux networking faults. "
        * 12,
        job_url=canonical,
        canonical_url=canonical,
        country="United States",
        remote_status="remote",
        department="Support",
        content_fingerprint=f"fingerprint-{number}",
    )


@dataclass
class FrozenCollector:
    jobs: list[Job]

    def collect(self, target: SourceTarget) -> CollectionResult:
        return CollectionResult(source="fixture", target=target, jobs=self.jobs, status="success")


def import_records(repo: SQLiteRepository, *records: HistoricalRecord, client: str = "taiwo"):
    return repo.import_historical_records(
        client_id=client, workbook_sha256="a" * 64, records=records
    )


@pytest.mark.parametrize(
    ("value", "expected"),
    [("Applied", "applied"), ("Not Applied", "not_applied"), ("", "unknown")],
)
def test_operator_statuses_are_preserved(value, expected):
    assert operator_status(value) == expected


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (
            "https://job-boards.greenhouse.io/acme/jobs/123?utm_source=test",
            ("greenhouse", "acme", "123"),
        ),
        (
            "https://jobs.ashbyhq.com/acme/0c7db8b0-e70a-42f8-9c96-bd680f404401/application",
            ("ashby", "acme", "0c7db8b0-e70a-42f8-9c96-bd680f404401"),
        ),
        (
            "https://jobs.lever.co/acme/0c7db8b0-e70a-42f8-9c96-bd680f404401",
            ("lever", "global:acme", "0c7db8b0-e70a-42f8-9c96-bd680f404401"),
        ),
        (
            "https://jobs.eu.lever.co/acme/0c7db8b0-e70a-42f8-9c96-bd680f404401/apply",
            ("lever", "eu:acme", "0c7db8b0-e70a-42f8-9c96-bd680f404401"),
        ),
        (
            "https://acme.wd5.myworkdayjobs.com/en-US/acme/job/Austin/Support-Engineer_REQ123",
            ("workday", "acme.wd5.myworkdayjobs.com:acme:acme", "REQ123"),
        ),
    ],
)
def test_supported_source_url_identity_contract(url, expected):
    assert source_identity(url) == expected


def test_unresolved_supported_source_and_unsupported_source_are_url_only():
    assert source_identity("https://jobs.lever.co/acme/not-a-uuid") == (None, None, None)
    assert source_identity("https://careers.example.test/jobs/123") == (None, None, None)


@pytest.mark.parametrize("status", ["applied", "not_applied", "unknown"])
def test_all_historical_statuses_suppress_by_exact_identity(tmp_path, status):
    repo = SQLiteRepository(tmp_path / "jobs.sqlite")
    old = job("123", url="https://job-boards.greenhouse.io/acme/jobs/123")
    import_records(repo, record(str(old.canonical_url), status))
    repo.upsert_job(old)
    assert repo.select_deliveries([old], "taiwo", "csv") == []


def test_url_only_suppression_is_conservative_and_client_scoped(tmp_path):
    repo = SQLiteRepository(tmp_path / "jobs.sqlite")
    old_url = "https://careers.example.test/jobs/123?utm_source=mail"
    import_records(repo, record(old_url, source=None, source_board_id=None, source_job_id=None))
    same_url = job(
        "different",
        source="unsupported",
        board="board",
        url="https://careers.example.test/jobs/123",
    )
    repo.upsert_job(same_url)
    assert repo.select_deliveries([same_url], "taiwo", "csv") == []
    assert repo.select_deliveries([same_url], "another-client", "csv") == [same_url]


def test_title_or_company_alone_never_suppresses_and_different_provider_id_delivers(tmp_path):
    repo = SQLiteRepository(tmp_path / "jobs.sqlite")
    import_records(repo, record("https://job-boards.greenhouse.io/acme/jobs/123"))
    same_title = job("456", title="Support Engineer", company="Acme")
    repo.upsert_job(same_title)
    assert repo.select_deliveries([same_title], "taiwo", "csv") == [same_title]


def test_import_is_idempotent_and_retains_provenance_without_jobs(tmp_path):
    repo = SQLiteRepository(tmp_path / "jobs.sqlite")
    item = record("https://job-boards.greenhouse.io/acme/jobs/123", status="applied")
    assert import_records(repo, item) == (1, 0)
    assert import_records(repo, item) == (0, 1)
    with repo.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0
        row = connection.execute(
            "SELECT original_url, operator_status, source_sheet, source_row FROM historical_job_links"
        ).fetchone()
    assert tuple(row) == (item.original_url, "applied", "History", 2)


def test_pipeline_persists_and_matches_historical_job_but_exports_only_unseen_job(tmp_path):
    repo = SQLiteRepository(tmp_path / "jobs.sqlite")
    historical = job("123", url="https://job-boards.greenhouse.io/acme/jobs/123")
    unseen = job("456", url="https://job-boards.greenhouse.io/acme/jobs/456")
    import_records(repo, record(str(historical.canonical_url)))
    summary = run_pipeline(
        collector=FrozenCollector([historical, unseen]),
        target=SourceTarget(board_id="acme", company="Acme"),
        profile=SearchBrief(client_id="taiwo", target_roles=["Support Engineer"]),
        repository=repo,
        csv_path=tmp_path / "delivery.csv",
    )
    assert summary.received == 2 and summary.matched == 2 and summary.exported == 1
    with repo.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 2
        assert connection.execute("SELECT COUNT(*) FROM job_matches").fetchone()[0] == 2


def test_historical_records_reconcile_csv_fixture(tmp_path):
    path = tmp_path / "history.csv"
    path.write_text(
        "sheet,row,title,company,url,status\n"
        "Sheet 1,2,One,Acme,https://job-boards.greenhouse.io/acme/jobs/123,Applied\n"
        "Sheet 1,3,Two,Acme,https://careers.example.test/jobs/456,\n",
        encoding="utf-8",
    )
    rows = historical_records(path)
    assert len(rows) == 2
    assert rows[0].operator_status == "applied"
    assert rows[1].operator_status == "unknown" and rows[1].source is None


def test_not_applied_does_not_create_blacklist_evidence(tmp_path):
    path = tmp_path / "history.csv"
    path.write_text(
        "sheet,row,title,company,url,status\n"
        "Sheet 1,2,One,Acme,https://job-boards.greenhouse.io/acme/jobs/123,Not Applied\n",
        encoding="utf-8",
    )
    assert explicit_blacklist_evidence(path) == []


def test_explicit_blacklist_sheet_is_preserved_separately(tmp_path):
    evidence = [
        HistoricalBlacklistEvidence(
            value="Acme", kind="company", source_sheet="Blacklisted", source_row=1
        )
    ]
    repo = SQLiteRepository(tmp_path / "jobs.sqlite")
    item = record("https://job-boards.greenhouse.io/acme/jobs/123", status="not_applied")
    repo.import_historical_records(
        client_id="taiwo", workbook_sha256="b" * 64, records=[item], blacklist_evidence=evidence
    )
    with repo.connect() as connection:
        assert (
            connection.execute("SELECT COUNT(*) FROM historical_blacklist_evidence").fetchone()[0]
            == 1
        )


def test_11107_row_reconciliation_import_is_supported(tmp_path):
    statuses = ["applied"] * 9714 + ["not_applied"] * 967 + ["unknown"] * 426
    records = [
        record(
            f"https://careers.example.test/jobs/{index}",
            status=status,
            source=None,
            source_board_id=None,
            source_job_id=None,
            source_row=index + 2,
        )
        for index, status in enumerate(statuses)
    ]
    repo = SQLiteRepository(tmp_path / "jobs.sqlite")
    assert repo.import_historical_records(
        client_id="taiwo", workbook_sha256="c" * 64, records=records
    ) == (11107, 0)
    with repo.connect() as connection:
        counts = dict(
            connection.execute(
                "SELECT operator_status, COUNT(*) FROM historical_job_links GROUP BY operator_status"
            ).fetchall()
        )
    assert counts == {"applied": 9714, "not_applied": 967, "unknown": 426}


# Exact optional-provider identities only; no new provider is approved to publish.
_OPTIONAL_IDENTITIES = [
    ("workable", "acme", "WORKABLE001",
     "https://apply.workable.com/acme/j/WORKABLE001", "/apply"),
    ("pinpoint", "acme", "0c7db8b0-e70a-42f8-9c96-bd680f404401",
     "https://acme.pinpointhq.com/en/postings/0c7db8b0-e70a-42f8-9c96-bd680f404401", "/applications/new"),
    ("teamtailor", "acme", "12345",
     "https://acme.teamtailor.com/jobs/12345-software-engineer", "/applications/new"),
    ("breezy", "acme", "a12b34c56d",
     "https://acme.breezy.hr/p/a12b34c56d-software-engineer", "/apply"),
    ("personio", "acme.jobs.personio.de", "12345",
     "https://acme.jobs.personio.de/job/12345", ""),
    ("recruitee", "acme", "software-engineer",
     "https://acme.recruitee.com/o/software-engineer", "/c/new"),
]


@pytest.mark.parametrize("source,board,posting,url,form", _OPTIONAL_IDENTITIES)
def test_optional_provider_history_is_exact_and_does_not_infer_aliases(source, board, posting, url, form):
    identity = (source, board, posting)
    assert source_identity(url) == source_identity(url + form) == identity
    for invalid in (
        url.replace("https://", "http://"),
        url.replace("https://", "https://user@"),
        url.replace("/", "%2F", 2),
        url.replace("https://", "https://evil.example/"),
        url + "?tracking=foo",
        url + "#application",
        url + "/unrelated",
        url.replace(posting, "%2F" + posting),
        url.replace(posting, posting + "%2fapply"),
        url.replace("https://", "https://\t"),
    ):
        assert source_identity(invalid) == (None, None, None)
    other_board = url.replace("acme", "other")
    other_post = url.replace(posting, {
        "workable": "WORKABLE002", "pinpoint": "1c7db8b0-e70a-42f8-9c96-bd680f404401",
        "teamtailor": "12346", "breezy": "a12b34c56e", "personio": "12346",
        "recruitee": "another-engineer",
    }[source])
    assert source_identity(other_board) != identity
    assert source_identity(other_post) != identity


@pytest.mark.parametrize("source,board,posting,url,form", _OPTIONAL_IDENTITIES)
def test_optional_provider_alias_suppression_uses_actual_historical_delivery_select(
    tmp_path, source, board, posting, url, form,
):
    repo = SQLiteRepository(tmp_path / "jobs.sqlite")
    import_records(repo, record(url + form))
    candidate = job(posting, source=source, board=board, url=url)
    repo.upsert_job(candidate)
    assert repo.is_historically_surfaced(candidate, "taiwo", "csv")
    assert not repo.is_historically_surfaced(candidate, "another-client", "csv")
    assert repo.select_deliveries([candidate], "taiwo", "csv") == []
    # Typed Teamtailor, Pinpoint, Recruitee, Personio and Breezy proofs are mandatory, so the legacy CSV path
    # must also hold the otherwise history-clean other-client candidate.
    assert repo.select_deliveries([candidate], "another-client", "csv") == (
        [] if source in {"teamtailor", "pinpoint", "recruitee", "personio", "breezy"} else [candidate]
    )
    # Same provider token on a different exact employer must not inherit
    # another tenant's history.
    foreign_url = url.replace("acme", "other")
    _, foreign_board, _ = source_identity(foreign_url)
    assert foreign_board is not None and foreign_board != board
    foreign = job(posting, source=source, board=foreign_board, url=foreign_url)
    assert not repo.is_historically_surfaced(foreign, "taiwo", "csv")


def test_optional_provider_only_documented_route_variations_are_equivalent():
    assert source_identity("https://acme.teamtailor.com/jobs/12345-renamed") == ("teamtailor", "acme", "12345")
    assert source_identity("https://acme.breezy.hr/p/a12b34c56d") == ("breezy", "acme", "a12b34c56d")
    assert source_identity("https://apply.workable.com/acme/j/WORKABLE001/apply/") == (
        "workable", "acme", "WORKABLE001",
    )
    assert source_identity("https://acme.jobs.personio.com/job/12345") == (
        "personio", "acme.jobs.personio.com", "12345",
    )
    # Exact board+slug is a history alias, not the employer's numeric ATS ID.
    # The public page and separately observed same-offer form are equivalent.
    identity = ("recruitee", "acme", "software-engineer")
    assert source_identity("https://acme.recruitee.com/o/software-engineer") == identity
    assert source_identity("https://acme.recruitee.com/o/software-engineer/c/new") == identity
    from job_scout.recruitee_identity import numeric_id

    assert numeric_id(identity[2]) is None
    assert source_identity("https://acme.recruitee.com/o/12345") != identity
    for unknown in (
        "https://apply.workable.com/j/WORKABLE001",
        "https://acme.jobs.personio.de/job/12345/apply",
        "https://acme.recruitee.com/o/software-engineer/apply",
        "https://acme.recruitee.com/o/software-engineer/c/new/another",
        "https://acme.recruitee.com:443/o/software-engineer",
        "https://acme.recruitee.com.evil.example/o/software-engineer",
        "https://acme.recruitee.com/o/software%2Dengineer",
        "https://acme.recruitee.com/o/software-engineer/c/new?other=1",
        "https://apply.workable.com:443/acme/j/WORKABLE001",
        "https://acme.pinpointhq.com.evil.example/en/postings/0c7db8b0-e70a-42f8-9c96-bd680f404401",
        "https://acme.jobs.personio.de:443/job/12345",
        "https://[malformed",
    ):
        assert source_identity(unknown) == (None, None, None)


def test_explicit_greenhouse_embed_history_is_exact_identity_without_guessing_custom_board(tmp_path):
    embed = "https://boards.greenhouse.io/embed/job_app?for=acme&token=123"
    assert source_identity(embed) == ("greenhouse", "acme", "123")
    assert source_identity(embed+"&token=123") == (None, None, None)
    assert source_identity(embed+"&gh_jid=999") == (None, None, None)
    assert source_identity("https://careers.example/jobs?gh_jid=123") == (None, None, None)
    candidate = job("123", url="https://job-boards.greenhouse.io/acme/jobs/123")
    repo = SQLiteRepository(tmp_path/"greenhouse-embed-history.sqlite")
    import_records(repo, record(embed))
    repo.upsert_job(candidate)
    assert repo.is_historically_surfaced(candidate, "taiwo", "csv")
    assert repo.select_deliveries([candidate], "taiwo", "csv") == []



def test_blacklist_import_requires_explicit_sheet_name_and_preserves_provenance(tmp_path):
    # Only synthetic worksheet fixtures, including negative and draft labels.
    sheets = {
        "Blacklisted!!!!": [(3, ["Fixture North"]), (7, ["Do not bid here"]), (11, ["", "Fixture West"])],
        "  bLaCkLiSt  ": [(2, ["Fixture East"])],
        "BLACKLISTED": [(8, ["Fixture South"])],
        "Not Blacklisted": [(2, ["Not Restricted"])],
        "Blacklist exclusions": [(2, ["Excluded From List"])],
        "Blacklist review drafts": [(2, ["Not Approved"])],
        "Blacklist Backup": [(2, ["Archived Candidate"])],
        "Company Blacklist": [(2, ["Unknown List"])],
        "Unblacklisted": [(2, ["Restored Candidate"])],
        "History": [(1, ["TITLE", "COMPANY NAME", "LINKS", "STATUS"]),
                    (2, ["Engineer", "Not Applied Co", "https://jobs.example.invalid/a", "Not Applied"])],
    }
    path = tmp_path / "explicit-sheets.xlsx"
    namespace = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    rel_namespace = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    package_namespace = "http://schemas.openxmlformats.org/package/2006/relationships"
    with zipfile.ZipFile(path, "w") as archive:
        workbook_sheets = []
        relationships = []
        for index, (name, rows) in enumerate(sheets.items(), start=1):
            workbook_sheets.append(f'<sheet name={quoteattr(name)} sheetId="{index}" r:id="rId{index}"/>')
            relationships.append(f'<Relationship Id="rId{index}" Target="worksheets/sheet{index}.xml"/>')
            lines = []
            for number, values in rows:
                cells = "".join(f'<c r="{chr(65 + col)}{number}" t="inlineStr"><is><t>'
                                f'{escape(value)}</t></is></c>' for col, value in enumerate(values))
                lines.append(f'<row r="{number}">{cells}</row>')
            archive.writestr(f"xl/worksheets/sheet{index}.xml",
                             f'<worksheet xmlns="{namespace}"><sheetData>{"".join(lines)}</sheetData></worksheet>')
        archive.writestr("xl/workbook.xml",
                         f'<workbook xmlns="{namespace}" xmlns:r="{rel_namespace}">'
                         f'<sheets>{"".join(workbook_sheets)}</sheets></workbook>')
        archive.writestr("xl/_rels/workbook.xml.rels",
                         f'<Relationships xmlns="{package_namespace}">{"".join(relationships)}</Relationships>')

    evidence = explicit_blacklist_evidence(path)
    assert evidence == [
        HistoricalBlacklistEvidence("Fixture North", "company", "Blacklisted!!!!", 3),
        HistoricalBlacklistEvidence("Do not bid here", "note", "Blacklisted!!!!", 7),
        HistoricalBlacklistEvidence("Fixture West", "company", "Blacklisted!!!!", 11),
        HistoricalBlacklistEvidence("Fixture East", "company", "  bLaCkLiSt  ", 2),
        HistoricalBlacklistEvidence("Fixture South", "company", "BLACKLISTED", 8),
    ]
    records = historical_records(path)
    assert len(records) == 1 and records[0].operator_status == "not_applied"
    repo = SQLiteRepository(tmp_path / "synthetic.sqlite")
    for client in ("fixture-us", "fixture-eu"):
        assert repo.import_historical_records(client_id=client, workbook_sha256="d" * 64,
                                              records=records, blacklist_evidence=evidence) == (1, 0)
    assert repo.import_historical_records(client_id="fixture-us", workbook_sha256="d" * 64,
                                          records=records, blacklist_evidence=evidence) == (0, 1)
    with repo.connect() as connection:
        saved = connection.execute(
            "SELECT client_id,value,kind,source_sheet,source_row FROM historical_blacklist_evidence ORDER BY id"
        ).fetchall()
    assert [tuple(row) for row in saved] == [
        (client, e.value, e.kind, e.source_sheet, e.source_row)
        for client in ("fixture-us", "fixture-eu") for e in evidence
    ]
