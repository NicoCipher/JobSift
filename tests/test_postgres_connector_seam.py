"""All six real source connector paths, with synthetic driver/authority only."""
from __future__ import annotations

import ast
import json
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace as NS

import psycopg
import pytest
from psycopg.rows import dict_row

from job_scout import operator_provisioning, pilot_attribution, strict_release_guard
from job_scout.service.errors import ServiceError
from job_scout.service.read_store import ReadStore
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.factory import create_repository
from job_scout.storage.postgres import POSTGRES_SCHEMA_VERSION
from job_scout.storage.postgres_connect import (
    NeonTransferAdmissionHeld,
    connect_postgres,
    guarded_postgres_scope,
)

DSN = "postgresql://synthetic.invalid/fixture"
GUARD = "JOBSIFT_NEON_TRANSFER_GUARD"
ROOT = Path(__file__).resolve().parents[1]
SITES = (
    "repository", "batch_review", "strict_review", "read_service",
    "operator_health", "pilot_attribution",
)


class FakeRaw:
    def __init__(self):
        self.events = []
        self.statement = ""

    def cursor(self):
        return self

    def execute(self, statement, parameters=()):
        self.statement = statement
        self.events.append(("execute", statement, parameters))
        return self

    def fetchone(self):
        if "schema_version" in self.statement:
            return {"schema_version": POSTGRES_SCHEMA_VERSION}
        if "pg_trigger" in self.statement:
            return {"count": 6}
        return (1,)

    def commit(self):
        self.events.append(("commit",))

    def rollback(self):
        self.events.append(("rollback",))

    def close(self):
        self.events.append(("close",))

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.events.append(("context_exit",))


@pytest.fixture(autouse=True)
def no_real_driver(monkeypatch):
    monkeypatch.setenv("JOBSIFT_PERSISTENCE_BACKEND", "postgres")
    monkeypatch.setenv("NEON_DATABASE_URL", DSN)
    monkeypatch.delenv(GUARD, raising=False)

    def denied(*args, **kwargs):
        pytest.fail("Unexpected raw driver connection")

    monkeypatch.setattr(psycopg, "connect", denied)


def _prepare_pilot(monkeypatch, tmp_path):
    # Exercise actual main admission and connector, synthetic metadata only.
    proof = {"manifest_sha256": "manifest", "replacement_routes": ["ashby:fixture"],
             "allocations": {}, "binding": {"run_number": 1, "sha": "sha", "pin": "pin", "run_id": "run"},
             "displaced_routes": []}
    held = [{"job_id": f"held-{i}", "canonical_url": f"https://example.invalid/held-{i}",
             "group_id": f"group-{i}"} for i in range(4)]
    for name, content in (
        ("repeat-invalid-pilot.json", proof), ("manifest.json", {}), ("fan.json", {}),
        ("evidence.json", {"batches": {"US": "batch"}, "held": held, "github_run_id": "run"}),
    ):
        (tmp_path / name).write_text(json.dumps(content))
    shards = tmp_path / "shards"
    shards.mkdir()
    (shards / "shard.json").write_text("{}")
    manifest = NS(manifest_sha256="manifest")
    fan = NS(replayed=False, shard_manifest_sha256="manifest", artifact_set_sha256="set", status="success")
    monkeypatch.setattr(pilot_attribution.CollectionShardManifest, "model_validate_json", lambda _: manifest)
    monkeypatch.setattr(pilot_attribution.ShardCollectionArtifact, "model_validate_json", lambda _: object())
    monkeypatch.setattr(pilot_attribution.FanInReport, "model_validate_json", lambda _: fan)
    monkeypatch.setattr(pilot_attribution, "load_production_registry", lambda _: object())
    monkeypatch.setattr(pilot_attribution, "validate_complete_artifact_set", lambda **_: None)
    monkeypatch.setattr(pilot_attribution, "allocations", lambda *_: {})
    monkeypatch.setattr(pilot_attribution, "check_receipts", lambda *_: 1)
    monkeypatch.setattr(pilot_attribution, "_artifact_set_sha", lambda _: "set")
    monkeypatch.setattr(pilot_attribution, "budget_ok", lambda *_a, **_k: True)
    monkeypatch.setattr(pilot_attribution, "replacement_jobs", lambda *_: (
        {"fixture": 1}, {"new": NS(canonical_url="https://example.invalid/new")},
    ))
    monkeypatch.setattr(pilot_attribution, "read_evidence", lambda *_a, **_k: None)
    monkeypatch.setattr(sys, "argv", ["fixture", "--plan-dir", str(tmp_path), "--shards", str(shards),
                                      "--receipts", str(tmp_path), "--fan-in", str(tmp_path / "fan.json"),
                                      "--evidence-input", str(tmp_path / "evidence.json")])


def _invoke(site, monkeypatch, tmp_path, *, legacy_connect=None):
    if site == "repository":
        # Actual constructor connects before returning, even initialized-only.
        return create_repository(tmp_path / "unused.sqlite", initialized_only=True)
    if site == "batch_review":
        monkeypatch.setattr(DailyBatchStore, "_load", staticmethod(lambda _c, _id: "batch"))
        monkeypatch.setattr(DailyBatchStore, "_frozen_rows", staticmethod(lambda _c, _r: [{"fixture": "row"}]))
        return DailyBatchStore.review_readonly(str(tmp_path / "unused.sqlite"), "batch")
    if site == "strict_review":
        with strict_release_guard.reading(tmp_path / "unused.sqlite") as c:
            return c.execute("SELECT 1").fetchone()
    if site == "read_service":
        store = ReadStore(NS(config=NS()))
        with store.connect() as c:
            return c.execute("SELECT 1").fetchone()
    if site == "operator_health":
        creds = NS(refresh=lambda _: None)
        return operator_provisioning.health_check(
            DSN, NS(session=NS(credentials=creds)),
            database_connect=legacy_connect, request_factory=object,
        )
    if site == "pilot_attribution":
        _prepare_pilot(monkeypatch, tmp_path)
        return pilot_attribution.main()
    raise AssertionError("unknown fixture")


@pytest.mark.parametrize("site", SITES)
@pytest.mark.parametrize("mode", [None, "false", "true"])
def test_all_source_paths_exact_legacy_or_controlled_connection(site, mode, monkeypatch, tmp_path):
    if mode is not None:
        monkeypatch.setenv(GUARD, mode)
    raw = FakeRaw()
    calls = []

    def connector(database_url, **kwargs):
        calls.append((database_url, kwargs))
        return raw

    def controlled(*, site: str, database_url, **kwargs):
        assert site == requested_site
        return connector(database_url, **kwargs)

    requested_site = site
    if mode == "true":
        with guarded_postgres_scope(controlled):
            _invoke(site, monkeypatch, tmp_path)
    else:
        monkeypatch.setattr(psycopg, "connect", connector)
        _invoke(site, monkeypatch, tmp_path)

    expected = (
        {"connect_timeout": 8, "options": "-c default_transaction_read_only=on"}
        if site == "operator_health" else
        {"row_factory": dict_row, "connect_timeout": 5}
    )
    if site in {"repository", "batch_review", "read_service"}:
        expected["autocommit"] = False
    assert calls == [(DSN, expected)]
    sql = [event[1] for event in raw.events if event[0] == "execute"]
    if site == "repository":
        assert sql[0] == "SET LOCAL lock_timeout = '5s'"
        assert ("commit",) in raw.events and raw.events[-1] == ("close",)
    elif site in {"batch_review", "read_service", "strict_review"}:
        assert "READ ONLY" in sql[0]
        assert sql[1] == "SET LOCAL statement_timeout = '5s'"
        assert raw.events[-2:] == [("rollback",), ("close",)]
    elif site == "operator_health":
        assert sql == ["SELECT 1"] and raw.events[-1] == ("context_exit",)
    else:
        assert sql == ["SET TRANSACTION READ ONLY", "SET LOCAL statement_timeout = '10s'"]
        assert raw.events[-1] == ("context_exit",)


@pytest.mark.parametrize("site", SITES)
@pytest.mark.parametrize("mode", ["true", "TRUE", "", "unknown"])
def test_all_source_paths_hold_without_authority(site, mode, monkeypatch, tmp_path):
    monkeypatch.setenv(GUARD, mode)
    error = {
        "repository": NeonTransferAdmissionHeld,
        "batch_review": sqlite3.DatabaseError,
        "strict_review": sqlite3.DatabaseError,
        "read_service": ServiceError,
        "operator_health": operator_provisioning.ProvisioningFailure,
        "pilot_attribution": NeonTransferAdmissionHeld,
    }[site]

    def forbidden_legacy(*_a, **_k):
        pytest.fail("Legacy injectable health connector bypass")

    with pytest.raises(error) as failure:
        _invoke(site, monkeypatch, tmp_path, legacy_connect=forbidden_legacy)
    assert DSN not in str(failure.value)
    if site == "operator_health":
        assert failure.value.code == "DATABASE_UNAVAILABLE"


def test_health_legacy_injection_unchanged_guard_off(monkeypatch, tmp_path):
    raw = FakeRaw()
    calls = []

    def legacy(url, **kwargs):
        calls.append((url, kwargs))
        return raw

    assert _invoke("operator_health", monkeypatch, tmp_path, legacy_connect=legacy)["database_status"] == "connected"
    assert calls == [(DSN, {"connect_timeout": 8, "options": "-c default_transaction_read_only=on"})]


def test_guarded_health_never_uses_legacy_connector(monkeypatch, tmp_path):
    monkeypatch.setenv(GUARD, "true")
    raw = FakeRaw()

    def blocked(*_a, **_k):
        pytest.fail("Legacy test connector bypass")

    with guarded_postgres_scope(lambda **_: raw):
        assert _invoke("operator_health", monkeypatch, tmp_path, legacy_connect=blocked)["database_status"] == "connected"


def test_scoped_adapter_denial_redaction_no_retry_and_mode_change(monkeypatch):
    monkeypatch.setenv(GUARD, "true")
    attempts = []

    def deny(**kwargs):
        attempts.append(kwargs)
        raise OSError("private credential canary")

    with guarded_postgres_scope(deny):
        with pytest.raises(NeonTransferAdmissionHeld, match="^Postgres transfer admission held$") as failure:
            connect_postgres("repository", DSN)
        assert failure.value.__suppress_context__
        assert len(attempts) == 1
        with pytest.raises(NeonTransferAdmissionHeld), guarded_postgres_scope(lambda **_: FakeRaw()):
            pytest.fail("Nested replacement scope permitted")
        monkeypatch.setenv(GUARD, "false")
        with pytest.raises(NeonTransferAdmissionHeld):
            connect_postgres("repository", DSN)
        assert len(attempts) == 1
    monkeypatch.setenv(GUARD, "true")
    with pytest.raises(NeonTransferAdmissionHeld):
        connect_postgres("repository", DSN)


def test_guarded_scope_denies_unknown_site_and_missing_connection(monkeypatch):
    monkeypatch.setenv(GUARD, "true")
    calls = []
    with guarded_postgres_scope(lambda **kwargs: calls.append(kwargs)):
        for site in ("wrong", None, []):
            with pytest.raises(NeonTransferAdmissionHeld):
                connect_postgres(site, DSN)
        assert not calls
        with pytest.raises(NeonTransferAdmissionHeld):
            connect_postgres("repository", DSN)
        assert len(calls) == 1


def test_raw_driver_source_inventory_and_explicit_inline_diagnostic_exception():
    """Regression inventory, not a security sandbox or arbitrary-code audit."""
    raw = []
    seam = []
    for path in sorted([*(ROOT / "job_scout").rglob("*.py"), *(ROOT / "scripts").rglob("*.py")]):
        tree = ast.parse(path.read_text())
        aliases = {"psycopg"}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                aliases.update(alias.asname or alias.name for alias in node.names if alias.name == "psycopg")
            elif isinstance(node, ast.ImportFrom) and node.module == "psycopg":
                assert not any(alias.name == "connect" for alias in node.names)
        relative = str(path.relative_to(ROOT))
        for node in ast.walk(tree):
            if (isinstance(node, ast.Attribute) and node.attr == "connect"
                    and isinstance(node.value, ast.Name) and node.value.id in aliases):
                raw.append(relative)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "connect_postgres":
                assert isinstance(node.args[0], ast.Constant)
                seam.append((relative, node.args[0].value))
    assert raw == ["job_scout/storage/postgres_connect.py"]
    assert sorted(site for _, site in seam) == sorted((*SITES, "canonical_profile_display"))
    assert [path for path, site in seam if site == "canonical_profile_display"] == [
        "job_scout/canonical_profile_once.py"
    ]
    inline = [path.name for path in (ROOT / ".github/workflows").glob("*.yml")
              if "psycopg.connect(" in path.read_text()]
    assert inline == ["diagnose-neon-target.yml"]  # Separate guard-on early hold; no real adapter.


@pytest.mark.parametrize("mode", [None, "false", "true", "unknown"])
def test_canonical_manual_site_holds_without_protected_context(mode, monkeypatch):
    if mode is not None:
        monkeypatch.setenv(GUARD, mode)
    calls = []
    with pytest.raises(NeonTransferAdmissionHeld):
        connect_postgres("canonical_profile_display", "", legacy_connect=lambda *a, **kw: calls.append((a, kw)))
    assert calls == []
