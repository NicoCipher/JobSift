import hashlib
import json
import os
import tempfile
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import TestCase, mock

import httpx

from job_scout.cypher_guard import fingerprint
from job_scout.cypher_trial import TrialBudget
from job_scout.delivery_destinations import ClientSheetDestinationStore
from job_scout.delivery_profiles import ClientDeliveryProfileStore
from job_scout.domain.daily_batch import BatchConflict
from job_scout.fresh_window import LAGOS
from job_scout.storage.sqlite import SQLiteRepository
from job_scout.targeted import ROOT, SIX, shortlist, verify
from job_scout.targeted_day import report
from job_scout.targeted_delivery import confirmed_links, rehearse, selected, transfer_room


class TestCopy:
    __test__ = False

    def __init__(self):
        self.rows = {k: [["Job Title", "Company Name", "Job Link", "Batch ID"]] for k in ("A", "B")}
        self.calls = 0

    def sheet_metadata(self, book):
        return [{"title": "A", "sheet_id": 1}, {"title": "B", "sheet_id": 2}]

    def read_table_rows(self, book, tab):
        return deepcopy(self.rows[tab])

    read_rows = read_table_rows

    def append_table_rows(self, book, tab, rows):
        self.calls += 1
        self.rows[tab].extend(rows)
        raise TimeoutError("lost response")


class Targeted(TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name)
        self.now = datetime.now(UTC)
        self.items = [
            {
                "region": "US",
                "board": b,
                "posting": p,
                "company": name,
                "title": "Software Engineer "+p,
                "countries": ["United States"],
                "location": "Remote US",
                "url": f"{ROOT}/{b}/jobs/{p}",
                "checked": self.now.isoformat(),
                "posted": (self.now - timedelta(hours=1)).isoformat(),
                "duties": "Build APIs",
                "remote": "Remote US",
                "attendance": "no recurring attendance detected",
                "fingerprint": "a"*64,
                "open_evidence": "official",
                "matcher": "fixture",
                "decision": "strong_match",
            }
            for (b,p),name in SIX.items()
        ]
        self.raw = json.dumps({"evidence": self.items}).encode()
        self.digest = hashlib.sha256(self.raw).hexdigest()
        self.approved = {x["url"] for x in self.items if x["posting"] not in {"8486463", "6292158004"}}

    def test_manual_lock_and_budget(self):
        from job_scout.targeted_delivery import run_locked
        workflow = Path(".github/workflows/targeted-us.yml").read_text()
        self.assertLess(workflow.index("group: jobsift-live-inventory-refresh"),
                        workflow.index("group: jobsift-client-delivery-mutation"))
        self.assertEqual(workflow.count("queue: max"), 2)
        self.assertNotIn("schedule:", workflow)
        with mock.patch.dict(os.environ, {
            "GITHUB_REPOSITORY": "NicoCipher/JobSift",
            "GITHUB_WORKFLOW": "JobSift targeted US delivery",
            "GITHUB_EVENT_NAME": "workflow_dispatch",
            "GITHUB_REF": "refs/heads/main", "GITHUB_RUN_ATTEMPT": "1",
        }):
            with self.assertRaisesRegex(BatchConflict, "transfer meter"):
                run_locked()
            os.environ["GITHUB_RUN_ATTEMPT"] = "2"
            with self.assertRaisesRegex(BatchConflict, "serialized"):
                run_locked()

    def test_us_scope(self):
        excluded = f"{ROOT}/reddit/jobs/8486463"
        for urls in ({f"{ROOT}/mercury/jobs/6292158004"}, {excluded}, self.approved | {excluded}):
            with self.assertRaises(BatchConflict):
                selected(self.raw, self.digest, urls, self.now)
        chosen = selected(self.raw, self.digest, self.approved, self.now)
        self.assertEqual(len(chosen), 4)
        self.assertNotIn(("reddit", "8486463"), chosen)

    def test_delivery_policy_and_lost_reply(self):
        self._journal_trial()

    def _journal_trial(self):
        book = "fixture"
        us = fingerprint(book, 1)
        self.enterContext(mock.patch("job_scout.cypher_guard.US", us))
        self.enterContext(mock.patch("job_scout.targeted_delivery.US", us))
        self.enterContext(mock.patch.dict(os.environ, {"JOBSIFT_CYPHER_EUROPE_TAB_ID":"2"}))
        gateway = TestCopy()
        repo = SQLiteRepository(self.path / "trial.db")
        dest = ClientSheetDestinationStore(repo).register_google_sheet(
            client_id="demo", destination_id="demo", display_name="test", spreadsheet=book,
            tab_name="A", column_mapping={k:k for k in gateway.rows["A"][0]}, gateway=gateway)
        ClientDeliveryProfileStore(repo).upsert(
            client_id="demo", destination_id="demo", sourcing_plan_id="demo", daily_quota=500,
            status="active", delivery_mode="auto", timezone="Africa/Lagos")

        with self.assertRaises(BatchConflict):
            rehearse(repo, gateway, "demo", "demo", self.raw, self.digest, self.approved,
                     allowance=lambda: (5_000_000_000, 4_000_000_000, 1))
        self.assertEqual(gateway.calls, 0)

        def send():
            return rehearse(repo, gateway, "demo", "demo", self.raw, self.digest, self.approved,
                            allowance=lambda: (5_000_000_000, 3_900_000_000, 10_000_000))

        with mock.patch.object(repo, "_scoped_match_row", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                send()
        with repo.connect() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 0)
        from job_scout.targeted_delivery import _register_scope
        fleet = next(x for x in self.items if x["board"] == "fleetio")
        _register_scope(repo, "demo", {("fleetio", fleet["posting"]): fleet}, "prior")
        with repo.connect() as c:
            original = c.execute("SELECT payload_json FROM jobs").fetchone()[0]
        self.assertEqual(send().status, "failed")
        with repo.connect() as c:
            self.assertEqual(c.execute("SELECT payload_json FROM jobs WHERE source_board_id='fleetio'").fetchone()[0], original)
        confirmed = confirmed_links(send(), gateway, dest, set(), repo)
        self.assertEqual(len(confirmed), 4)
        self.assertEqual(send().status, "delivered")
        gateway.rows["A"][1][2] = gateway.rows["A"][2][2]
        with self.assertRaises(ValueError):
            confirmed_links(send(), gateway, dest, set(), repo)
        self.assertEqual(gateway.calls, 1)
        self.assertEqual(len(gateway.rows["B"]), 1)
        with repo.connect() as c:
            for row in c.execute("SELECT payload_json FROM jobs"):
                self.assertFalse(json.loads(row[0])["description_text"])

    def test_evidence(self):
        with self.assertRaises(BatchConflict):
            selected(self.raw, self.digest, self.approved, self.now + timedelta(minutes=16))
        with self.assertRaises(BatchConflict):
            selected(self.raw, "stale", self.approved, self.now)
        self.assertFalse(transfer_room(5000000000, 3999999999, 2))
        self.assertFalse(transfer_room(5000000000, 1, None))

    def test_public_only(self):
        previous = {"failures":["failed"], "evidence":[]}
        urls = [f"{ROOT}/failed/jobs/1", f"{ROOT}/valid/jobs/1", "https://invalid.example/jobs/1"]
        picked = shortlist(urls, [previous, previous])
        self.assertNotIn("failed", picked)
        self.assertEqual(picked["valid"], {"1"})
        budget = TrialBudget(self.path / "test.sqlite")
        budget.start()
        payload = {
            "id": 1,
            "title": "Senior Software Engineer",
            "location": {"name":"Remote US"},
            "first_published": self.now.isoformat(),
            "absolute_url": urls[1],
            "content": "Build application features and backend services for users. " * 20,
        }

        def response(req):
            return httpx.Response(200, json=payload if req.url.path.endswith("/1") else {"jobs":[payload]})

        with httpx.Client(transport=httpx.MockTransport(response)) as client:
            items, failed = verify(client, budget, {"valid":{"1"}})
            self.assertFalse(failed)
            self.assertEqual(len(items), 1)
            self.assertNotIn(payload["content"], json.dumps(items))
            payload["content"] += " You must work in our office three days per week."
            self.assertFalse(verify(client, budget, {"valid":{"1"}})[0])

    def test_day_and_duplicates(self):
        start = datetime(2026, 12, 17, tzinfo=LAGOS)
        item, older = self.items[:2]
        item.update(checked=start.isoformat(), posted=start.astimezone(UTC).isoformat())
        older.update(checked=start.isoformat(), posted=(start-timedelta(seconds=1)).isoformat())
        data = {"counts":[1,5,0], "evidence":[item, item, older]}
        runs = [("id", data, {("US", x["url"]) for x in self.items})]
        with self.assertRaises(ValueError):
            report(start.date(), start, runs, [], [], [], closed=True)
        stats = report(start.date(), start+timedelta(days=1), runs, [], [], [], closed=True)
        self.assertEqual(stats["regions"]["US"], {"new":1, "older":1, "delivered":0})


    def test_projected_cooldown_matches_full_jobs(self):
        import sqlite3
        from job_scout.domain.models import Job
        from job_scout.normalization.company import employer_key
        from job_scout.storage.daily_batches import _targeted_recent_employers

        c = sqlite3.connect(":memory:")
        self.addCleanup(c.close)
        c.executescript("""
            CREATE TABLE jobs(id TEXT, payload_json TEXT);
            CREATE TABLE group_deliveries(job_id TEXT, client_id TEXT,
                                          destination TEXT, exported_at TEXT);
        """)
        cases = [
            ("  Ｍercury ", None, "us", "a", "10"),
            ("Mercury", None, "us", "a", "11"),
            ("Fleetio", " FLEETIO ", "us", "a", "11"),
            ("Reddit", None, "us", "a", "09"),
            ("Impiricus", None, "us", "b", "11"),
            ("Postscript", None, "other", "a", "11"),
            ("Other", None, "us", "a", "11"),
        ]
        for i, (company, eid, dest, client, date) in enumerate(cases):
            url = f"https://example.org/{i}"
            job = Job(id=str(i), company=company, employer_id=eid, source="greenhouse",
                      source_job_id=str(i), source_board_id="example", title="Engineer",
                      job_url=url, canonical_url=url, content_fingerprint="test",
                      description_text="long description " * 5000)
            c.execute("INSERT INTO jobs VALUES (?,?)", (job.id, job.model_dump_json()))
            c.execute("INSERT INTO group_deliveries VALUES (?,?,?,?)",
                      (job.id, client, dest, date))
        wanted = {"name:" + name.casefold() for name in SIX.values()} | {"id:fleetio"}
        for cutoff in ("09", "10", "11", "12"):
            old = {employer_key(Job.model_validate_json(row[0])) for row in c.execute(
                "SELECT j.payload_json FROM group_deliveries d JOIN jobs j ON j.id=d.job_id "
                "WHERE d.client_id=? AND d.destination=? AND d.exported_at>=?",
                ("a", "us", cutoff))}
            projected = _targeted_recent_employers(c, "a", "us", cutoff, wanted, postgres=False)
            self.assertEqual(projected, old & wanted)
            if cutoff == "10":
                self.assertEqual(projected, {"name:mercury", "id:fleetio"})

    def test_shared_discovery(self):
        from job_scout.targeted import combined_us, incremental_us
        budget = TrialBudget(self.path / "mixed.sqlite")
        budget.start()
        calls = []
        def query(q):
            calls.append(q)
            if len(calls) == 2:
                raise TimeoutError
            return [x["url"] for x in self.items] * 2

        def reply(request):
            calls.append(request.url.path)
            board = request.url.path.split("/")[3]
            rows = [dict(id=int(x["posting"]), title="Senior Software Engineer",
                         location={"name":"Remote US"}, absolute_url=x["url"],
                         first_published=(self.now - timedelta(hours=26 if board=="fleetio" else 0)).isoformat(),
                         content="Remote US. Build application features and backend services for users. " * 20)
                    for x in self.items if x["board"] == board]
            return httpx.Response(200, json={"jobs": rows} if calls[-1].endswith("/jobs")
                                  else next(r for r in rows if calls[-1].endswith(str(r["id"]))))
        summary = combined_us(budget, httpx.MockTransport(reply), ["reddit"], query, limit=12)
        self.assertEqual(summary["failures"], ["search"])
        self.assertEqual(len(calls), 10)
        self.assertEqual(len(summary["evidence"]), 4)
        self.assertEqual(len(set(calls)), len(calls))
        result = incremental_us(summary, self.approved, [], [], datetime.now(UTC))
        self.assertEqual((result["requests"],result["new"],result["older"]), (10,2,1))
        self.assertAlmostEqual(result["new_per_100"], 200/10)
        self.assertEqual(set(result["urls"]), self.approved)
        self.items = summary["evidence"]
        self.raw = json.dumps(summary).encode()
        self.digest = hashlib.sha256(self.raw).hexdigest()
        self._journal_trial()
        self.assertFalse(incremental_us(summary, self.approved, self.approved, [],
                                        datetime.now(UTC))["urls"])
        with self.assertRaises(ValueError):
            combined_us(budget, httpx.MockTransport(reply), ["reddit"], query, limit=12)

    def test_busy_board_preserves_search_budget(self):
        budget = TrialBudget(self.path / "tight.sqlite")
        budget.start()
        paths = []

        def reply(req):
            paths.append(req.url.path)
            board = paths[-1].split("/")[3]
            rows = [dict(id=i, title="Software Engineer", location={"name":"Remote US"},
                         first_published=self.now.isoformat(), absolute_url=f"{ROOT}/{board}/jobs/{i}",
                         content="Remote US. Build application features and backend services for users. " * 20)
                    for i in range(1, 20)]
            return httpx.Response(200, json={"jobs":rows} if paths[-1].endswith("/jobs")
                                  else rows[int(paths[-1].split("/")[-1])-1])

        from job_scout.targeted import combined_us
        summary = combined_us(budget, httpx.MockTransport(reply), ["busy"],
                              lambda q: [f"{ROOT}/extra/jobs/1"], limit=8)
        self.assertEqual(summary["counts"][1], 8)
        self.assertEqual(len(paths), 6)
        self.assertTrue(paths[-1].endswith("/extra/jobs/1"))
