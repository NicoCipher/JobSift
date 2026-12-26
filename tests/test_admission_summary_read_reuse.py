"""Real disposable SQLite admission snapshot/report read-volume regression."""
from __future__ import annotations

import __future__
import ast
import json
import socket
import tempfile
import unittest
from collections import Counter
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from job_scout.production_registry import ProductionSourceRegistry, ProductionTarget, sha256_json
from job_scout.storage.source_discovery import SourceDiscoveryStore
from job_scout.storage.sqlite import SQLiteRepository

NOW = datetime(2026, 12, 25, 12, tzinfo=UTC)
SOURCE = Path(__file__).resolve().parents[1] / "job_scout" / "source_discovery.py"
ADMISSION_SELECT = "SELECT target_identity,source,coordinates_json,company_hint,health_current_postings"


def actual_report_expressions():
    """Use the exact two real report expressions without running source I/O."""
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    result = []
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name in {"run_once", "main"}:
            matches = []
            for item in ast.walk(node):
                if isinstance(item, ast.Dict):
                    for key, value in zip(item.keys, item.values, strict=True):
                        if isinstance(key, ast.Constant) and key.value == "store":
                            matches.append(value)
            if len(matches) != 1:
                raise AssertionError(f"unexpected store report expression count: {node.name}")
            result.append(compile(ast.Expression(matches[0]), str(SOURCE), "eval"))
    if len(result) != 2:
        raise AssertionError("both runtime report expressions required")
    return result


def actual_overlay():
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    node = next(n for n in tree.body if isinstance(n, ast.FunctionDef)
                and n.name == "overlay_admitted_targets")
    namespace = {"ProductionSourceRegistry": ProductionSourceRegistry,
                 "ProductionTarget": ProductionTarget, "sha256_json": sha256_json,
                 "Counter": Counter, "Any": object}
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(SOURCE), "exec",
                 flags=__future__.annotations.compiler_flag), namespace)
    return namespace["overlay_admitted_targets"]


def logical_bytes(rows):
    # UTF-8 scalar cell bytes, no SQL parameters, wire/TLS/protocol or billed bytes.
    return sum(len(str(value).encode("utf-8")) for row in rows for value in row
               if value is not None)


class RecorderCursor:
    def __init__(self, cursor, capture, is_admission):
        self.cursor, self.capture, self.is_admission = cursor, capture, is_admission

    def fetchall(self):
        rows = self.cursor.fetchall()
        self.capture["bytes"] += logical_bytes(rows)
        self.capture["rows"] += len(rows)
        if self.is_admission:
            self.capture["admission_rows"] += len(rows)
            self.capture["admission_bytes"] += logical_bytes(rows)
        return rows

    def fetchone(self):
        row = self.cursor.fetchone()
        if row is not None:
            self.capture["bytes"] += logical_bytes([row])
            self.capture["rows"] += 1
        return row

    def __getattr__(self, name):
        return getattr(self.cursor, name)


class RecorderConnection:
    def __init__(self, inner, capture):
        self.inner, self.capture = inner, capture

    def execute(self, query, params=()):
        cursor = self.inner.execute(query, params)
        self.capture["queries"] += 1
        admission = query.startswith(ADMISSION_SELECT)
        self.capture["admission_queries"] += int(admission)
        return RecorderCursor(cursor, self.capture, admission)

    def __getattr__(self, name):
        return getattr(self.inner, name)


class ReadVolume(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(patch.stopall)
        patch.object(socket, "socket", side_effect=AssertionError("network denied")).start()
        patch.object(socket, "getaddrinfo", side_effect=AssertionError("DNS denied")).start()
        self.repository = SQLiteRepository(Path(self.temp.name) / "synthetic.sqlite")
        self.store = SourceDiscoveryStore(self.repository)
        self.base = ProductionSourceRegistry(
            registry_id="synthetic-base", target_universe_git_blob_sha="a"*40,
            health_manifest_sha256="b"*64, health_evidence_updated_at=NOW.isoformat(),
            target_counts_by_source={}, targets=[],
        )

    def seed(self, n=300):
        with self.repository.connect() as connection:
            for i in range(n+3):
                board = f"synthetic-board-{i:04}"
                active = i < n
                classification = "active" if i != n+2 else "invalid"
                checked = NOW - timedelta(hours=1 if active or i == n+2 else 49)
                connection.execute(
                    "INSERT INTO source_discovery_targets "
                    "(target_identity,source,coordinates_json,company_hint,first_discovered_at,"
                    "last_discovered_at,last_discovery_source,last_discovery_crawl_id,last_discovery_url,"
                    "latest_health_classification,latest_health_checked_at,latest_health_evidence_sha256,"
                    "health_current_postings,health_inventory_exact,admitted,admitted_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (f"greenhouse:{board}", "greenhouse", json.dumps({"board":board}),
                     f"Synthetic employer {i:04}", NOW.isoformat(), NOW.isoformat(), "fixture",
                     "fixture-crawl", "https://example.invalid/synthetic", classification,
                     checked.isoformat(), "c"*64, i % 17, 1, int(i != n+1), NOW.isoformat()),
                )

    def capture(self, call):
        data = {"connections":0, "queries":0, "rows":0, "bytes":0, "admission_queries":0,
                "admission_rows":0, "admission_bytes":0}
        original = self.repository.connect
        @contextmanager
        def connect():
            data["connections"] += 1
            with original() as conn:
                yield RecorderConnection(conn, data)
        with patch.object(self.repository, "connect", connect):
            output = call()
        return output, data

    def report(self, expression=None):
        admitted, evidence = self.store.admitted_snapshot(now=NOW,max_health_age_hours=48)
        runtime, overlay = actual_overlay()(self.base, admitted)
        overlay["health_evidence"] = evidence
        overlay["health_evidence_sha256"] = sha256_json(evidence)
        if expression is None:
            store_summary = self.store.summary(now=NOW,max_health_age_hours=48)
        else:
            store_summary = eval(expression, {}, {"store":self.store,"current":NOW,
                    "admitted":admitted,"admission_max_age_hours":48,
                    "args":type("Args",(),{"admission_max_age_hours":48})()})
        return {"store":store_summary,"runtime_overlay":overlay,
                "runtime_registry_sha256":sha256_json(runtime.model_dump(mode="json"))}

    def test_exact_two_report_sites(self):
        self.seed()
        oracle, baseline = self.capture(self.report)
        self.assertEqual((baseline["admission_queries"],baseline["admission_rows"]), (2,600))
        for expression in actual_report_expressions():
            output, metrics = self.capture(lambda:self.report(expression))
            self.assertEqual(output,oracle)
            self.assertEqual(metrics["connections"],baseline["connections"]-1)
            self.assertEqual(metrics["queries"],baseline["queries"]-1)
            self.assertEqual(metrics["admission_queries"],1)
            self.assertEqual(metrics["admission_rows"],300)
            self.assertEqual(metrics["admission_bytes"],baseline["admission_bytes"]//2)
            self.assertEqual(metrics["bytes"],baseline["bytes"]-metrics["admission_bytes"])
        print("before",baseline,"after",metrics)

    def test_empty_and_small_snapshot(self):
        for n in (0, 1):
            with self.subTest(n=n):
                with self.repository.connect() as connection:
                    connection.execute("DELETE FROM source_discovery_targets")
                self.seed(n)
                oracle, baseline = self.capture(self.report)
                for expression in actual_report_expressions():
                    output, metrics = self.capture(lambda:self.report(expression))
                    self.assertEqual(output,oracle)
                    self.assertEqual(metrics["admission_rows"],n)
                    self.assertEqual(metrics["queries"],baseline["queries"]-1)

    def test_standalone_still_validates_and_bad_snapshot_holds_before_report(self):
        for column,value in (("latest_health_evidence_sha256",None),
                             ("coordinates_json","bad-json"),
                             ("coordinates_json",'{"board":"other"}')):
            with self.subTest(column=column,value=value):
                with self.repository.connect() as connection:
                    connection.execute("DELETE FROM source_discovery_targets")
                self.seed(1)
                with self.repository.connect() as connection:
                    connection.execute(f"UPDATE source_discovery_targets SET {column}=? "
                                       "WHERE target_identity='greenhouse:synthetic-board-0000'",(value,))
                with self.assertRaises(ValueError):
                    self.store.summary(now=NOW)
                for expression in actual_report_expressions():
                    with self.assertRaises(ValueError):
                        self.report(expression)

    def test_standalone_age_validation_preserved(self):
        with self.assertRaises(ValueError):
            self.store.summary(now=NOW,max_health_age_hours=49)

    def test_runtime_count_always_matches_validated_snapshot_not_later_change(self):
        self.seed(2)
        admitted, evidence = self.store.admitted_snapshot(now=NOW)
        runtime, overlay = actual_overlay()(self.base, admitted)
        original_digest = sha256_json(runtime.model_dump(mode="json"))
        original_evidence_digest = sha256_json(evidence)
        with self.repository.connect() as connection:
            connection.execute("UPDATE source_discovery_targets SET admitted=0 "
                               "WHERE target_identity='greenhouse:synthetic-board-0000'")
        fresh = self.store.summary(now=NOW)
        self.assertEqual(fresh["runtime_admitted_targets"],1)
        for expression in actual_report_expressions():
            summary = eval(expression, {}, {"store":self.store,"current":NOW,
                    "admitted":admitted,"admission_max_age_hours":48,
                    "args":type("Args",(),{"admission_max_age_hours":48})()})
            self.assertEqual(summary["runtime_admitted_targets"],2)
        self.assertEqual(overlay["dynamic_admitted_targets"],2)
        self.assertEqual(sha256_json(runtime.model_dump(mode="json")),original_digest)
        self.assertEqual(sha256_json(evidence),original_evidence_digest)
