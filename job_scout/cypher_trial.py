"""One local trial ledger. Never assume separate Actions runners share a file."""

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Lock
from urllib.parse import urlsplit

import httpx

from job_scout.history import source_identity

MAX_REQUESTS = 1200
MAX_BOARDS = 453
MAX_HEALTH = 8
NEON_BYTES = 0


def require_transfer_guard():
    # A post-query estimate cannot stop a large result already sent by Neon.
    raise RuntimeError(
        "Ranked trial disabled: zero Neon allowance until metered ingress is enforced"
    )


class TrialBudget:
    def __init__(self, path):
        self.path = path

    def start(self):
        with sqlite3.connect(self.path) as c:
            c.execute(
                "CREATE TABLE IF NOT EXISTS trial(id INTEGER PRIMARY KEY,boards INTEGER,requests INTEGER,health INTEGER)"
            )
            c.execute(
                "CREATE TABLE IF NOT EXISTS claims(posting TEXT PRIMARY KEY,tab TEXT NOT NULL)"
            )
            c.execute("INSERT INTO trial VALUES(1,0,0,0)")

    def claim(self, keys, tab):
        # Commit before append. An ambiguous timeout must stay reserved,
        # including after process restart, until a readback reconciles it.
        try:
            with sqlite3.connect(self.path) as c:
                c.executemany(
                    "INSERT INTO claims VALUES(?,?)", [(json.dumps(k), tab) for k in keys]
                )
        except sqlite3.IntegrityError as exc:
            raise ValueError("duplicate posting reservation") from exc

    def counts(self):
        with sqlite3.connect(self.path) as c:
            return c.execute("SELECT boards,requests,health FROM trial WHERE id=1").fetchone()

    def debit(self, *, board=False, health=False):
        # Health counts as both a board and a request. Reserve before sending.
        with sqlite3.connect(self.path) as c:
            check = int(board or health)
            request = int(not board or health)
            if (
                c.execute(
                    "UPDATE trial SET boards=boards+?,requests=requests+?,health=health+? "
                    "WHERE id=1 AND boards+?<=? AND requests+?<=? AND health+?<=?",
                    (
                        check,
                        request,
                        int(health),
                        check,
                        MAX_BOARDS,
                        request,
                        MAX_REQUESTS,
                        int(health),
                        MAX_HEALTH,
                    ),
                ).rowcount
                != 1
            ):
                raise RuntimeError("trial budget unavailable or exhausted")


class MeteredTransport(httpx.BaseTransport):
    def __init__(self, budget, inner, *, health=False):
        self.budget = budget
        self.inner = inner
        self.health = health

    def handle_request(self, request):
        self.budget.debit(health=self.health)
        return self.inner.handle_request(request)

    def close(self):
        self.inner.close()


def posting_key(url):
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.username or parts.password:
        raise ValueError("untrusted apply link")
    if parts.hostname == "boards.greenhouse.io":
        url = parts._replace(netloc="job-boards.greenhouse.io").geturl()
    if parts.hostname == "apply.workable.com":
        path = parts.path.strip("/").split("/")
        if len(path) >= 3 and path[1] == "j":
            return "workable", (path[0].casefold(), path[2].casefold())
    source, board, posting = source_identity(url)
    if not source or not board or not posting:
        raise ValueError("unknown posting identity")
    return source, posting.casefold() if source in {"lever", "ashby"} else (
        board.casefold(),
        posting.casefold(),
    )


class RegionalGateway:
    """Wrap the existing ClientSheetPublisher for a serialized two-tab trial."""

    _writer = Lock()

    def __init__(self, gateway, region, *, book, tabs, header, budget):
        self.budget = budget
        if (
            set(tabs) != {"US", "Europe"}
            or len({n for n, _ in tabs.values()}) != 2
            or len({i for _, i in tabs.values()}) != 2
        ):
            raise ValueError("two distinct registered destinations required")
        self.book = book
        self.tabs = dict(tabs)
        self.header = list(header)
        self.link = self.header.index("Job Link")
        self.gateway = gateway
        self.tab, self.sheet_id = self.tabs[region]

    def sheet_metadata(self, book):
        if book != self.book:
            raise ValueError("wrong workbook")
        metadata = self.gateway.sheet_metadata(book)
        for name, identifier in self.tabs.values():
            if [r["sheet_id"] for r in metadata if r["title"] == name] != [identifier]:
                raise ValueError("tab identity changed")
        return metadata

    def read_table_rows(self, book, tab):
        if book != self.book or tab != self.tab:
            raise ValueError("wrong region")
        return self.gateway.read_table_rows(book, tab)

    def append_table_rows(self, book, tab, rows):
        if tab != self.tab or book != self.book:
            raise ValueError("wrong region")
        with self._writer:
            self.sheet_metadata(book)
            seen = set()
            for name, _ in self.tabs.values():
                table = self.gateway.read_table_rows(book, name)
                if not table or list(table[0]) != self.header:
                    raise ValueError("header mismatch")
                for row in table[1:]:
                    if len(row) <= self.link:
                        raise ValueError("incomplete sheet row")
                    seen.add(posting_key(row[self.link]))
            for row in rows:
                if len(row) != len(self.header):
                    raise ValueError("wrong row width")
                key = posting_key(row[self.link])
                if key in seen:
                    raise ValueError("duplicate posting")
                seen.add(key)
            self.budget.claim([posting_key(row[self.link]) for row in rows], tab)
            self.gateway.append_table_rows(book, tab, rows)


BOARDS = ("gamechanger", "voleon", "rula", "simspace-corporation", "bjakcareer")


def collect_isolated(path, boards=BOARDS):
    """One host, a single atomic budget and no production repository or credentials."""
    from job_scout.collectors.ashby import AshbyCollector
    from job_scout.domain.models import SourceTarget

    budget = TrialBudget(path)
    budget.start()

    def collect(board):
        budget.debit(board=True)
        transport = MeteredTransport(budget, httpx.HTTPTransport(retries=0))
        with httpx.Client(
            transport=transport, timeout=15, trust_env=False, follow_redirects=False
        ) as client:
            return AshbyCollector(client).collect(SourceTarget(board_id=board, company=board))

    with ThreadPoolExecutor(max_workers=5) as pool:
        return list(pool.map(collect, boards))


if __name__ == "__main__":
    from pathlib import Path

    ledger = Path("isolated-trial.sqlite")
    results = collect_isolated(ledger)
    print(
        json.dumps(
            {
                "counts": TrialBudget(ledger).counts(),
                "boards": [[r.target.board_id, r.status.value, len(r.jobs)] for r in results],
            }
        )
    )
    if any(r.status.value != "success" for r in results):
        raise SystemExit(1)
