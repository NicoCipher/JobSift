import os
from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace as Obj
from unittest import TestCase, mock

from job_scout.cypher_guard import Conflict
from job_scout.export.batch_sheets import ClientSheetPublisher
from job_scout.fresh_window import END, START, cohort, fill_spare, private_counts


class Gateway:
    def __init__(self):
        self.header = ["Job Title", "Company Name", "Job Link", "Job Description ", "Status", "Batch ID"]
        self.tables = {k: [self.header] for k in ("a", "b")}
        self.calls = 0

    def sheet_metadata(self, book):
        return [{"title": "a", "sheet_id": 1}, {"title": "b", "sheet_id": 2}]

    def read_table_rows(self, book, name):
        return self.tables[name]

    def append_table_rows(self, book, name, rows):
        self.calls += 1
        self.tables[name].extend(rows)


class Safety(TestCase):
    def setUp(self):
        from job_scout.cypher_guard import fingerprint

        pin = mock.patch.dict(os.environ, {"JOBSIFT_CYPHER_EUROPE_TAB_ID": "2"})
        pin.start()
        self.addCleanup(pin.stop)
        patch = mock.patch("job_scout.cypher_guard.US", fingerprint("book", 1))
        patch.start()
        self.addCleanup(patch.stop)
        g = self.g = Gateway()
        dest = Obj(client_id="x", destination_id="d", config_sha256="c", sheet_id=1,
                   spreadsheet_id="book", tab_name="a", header=tuple(g.header), header_sha256="h",
                   column_mapping={k: k for k in g.header if k != "Job Description "})
        req = Obj(client_id="x", destination_id="d", destination_config_sha256="c")
        result = Obj(request=req, items=[Obj(representative_job_id="1")], batch_id="first",
                     assembled_at=datetime.now(UTC))
        self.p = ClientSheetPublisher(result, g, dest)
        self.rows = [{"Job Title": "Developer", "Company Name": "Example",
                      "Job Link": "https://job-boards.greenhouse.io/example/jobs/123"}]

    def test_replacement_europe_tab_blocks_before_append(self):
        before = deepcopy(self.g.tables)
        self.g.append_table_rows = mock.Mock(side_effect=AssertionError("read only"))
        pair = self.p.plan(self.rows)
        changed = self.g.sheet_metadata("book")
        changed[1]["sheet_id"] = 3  # Same title, headers and rows.
        self.g.sheet_metadata = mock.Mock(return_value=changed)
        pre_send = mock.Mock()
        with self.assertRaisesRegex(Conflict, "Europe tab identity changed"):
            self.p.publish(self.rows, *pair, before_append=pre_send)
        with self.assertRaisesRegex(Conflict, "Europe tab identity changed"):
            self.p.plan(self.rows)
        pre_send.assert_not_called()
        self.g.append_table_rows.assert_not_called()
        self.assertEqual(self.g.tables, before)

    def test_bad_europe_pin_fails_closed(self):
        for value in ("", "invalid", "1", "3"):
            with (
                mock.patch.dict(os.environ, {"JOBSIFT_CYPHER_EUROPE_TAB_ID": value}),
                self.assertRaises(Conflict),
            ):
                self.p.plan(self.rows)
        self.assertEqual(self.g.calls, 0)

    def test_secondary_changes_after_plan(self):
        pair = self.p.plan(self.rows)
        self.g.tables["b"].append(["Other", "Example", "https://boards.greenhouse.io/example/jobs/123?x=y"])
        with self.assertRaises(Conflict):
            self.p.publish(self.rows, *pair)
        self.assertEqual(self.g.calls, 0)

    def test_reply_lost(self):
        pair = self.p.plan(self.rows)
        send = self.g.append_table_rows

        def uncertain(*args):
            send(*args)
            raise TimeoutError

        self.g.append_table_rows = uncertain
        with self.assertRaises(TimeoutError):
            self.p.publish(self.rows, *pair)
        self.p.publish(self.rows, *pair)
        self.assertEqual(self.g.calls, 1)
        self.p.result.batch_id = "other"
        with self.assertRaises(Conflict):
            self.p.plan(self.rows)

    def test_invalidated(self):
        pair = self.p.plan(self.rows)
        with self.assertRaises(Conflict):
            self.p.publish(self.rows, *pair, before_append=mock.Mock(side_effect=Conflict("held")))
        self.assertEqual(self.g.calls, 0)

    def test_time(self):
        row = [None] * 8
        row[4] = START.isoformat()
        self.assertTrue(cohort(row, END))
        row[4] = END.isoformat()
        self.assertFalse(cohort(row, END))
        row[4] = "2026-12-17T00:00:00+00:00"
        row[7] = "workable"
        self.assertFalse(cohort(row, END))

    def test_fill(self):
        leads = {"greenhouse:one": ["a"]}
        targets = [Obj(source="greenhouse", target_identity="greenhouse:" + k,
                       health_current_postings=1) for k in ["ONE", "two", "three"]]
        fill_spare(leads, targets, {"one", "two", "three"}, 1)
        self.assertEqual(leads, {"greenhouse:one": ["a"], "greenhouse:two": []})

    def test_second_prepared_writer_and_same_batch_duplicates(self):
        pair = self.p.plan(self.rows)
        self.g.tables["a"].append(["Developer", "Example", self.rows[0]["Job Link"], "", "", "other"])
        with self.assertRaises(Conflict):
            self.p.publish(self.rows, *pair)
        self.g.tables["a"].pop()
        self.p.result.items *= 2
        with self.assertRaises(Conflict):
            self.p.plan(self.rows * 2)
        self.assertEqual(self.g.calls, 0)

    def test_private_baseline_and_regions(self):
        def row(i, market="US"):
            return [market, "board", str(i), f"url{i}", START.isoformat(), "", "",
                    "greenhouse", False, "strong_match", [], "remote"]
        baseline = [row(i) for i in range(9)]
        candidates = [row(1), row(9), row(10, "Europe"), row(10, "Europe"), row(11)]
        approved = {(r[0], r[3]) for r in candidates}
        counts, rates = private_counts(candidates, approved, baseline, ["url11"], END, str, 200)
        self.assertEqual(counts, {"US": 1, "Europe": 1})
        self.assertEqual(rates, {"US": 0.5, "Europe": 0.5})
