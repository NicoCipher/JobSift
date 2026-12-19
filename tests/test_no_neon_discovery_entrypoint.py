import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from validation.no_neon_discovery.run import discovery_environment, run_isolated


class LocalDiscoveryTests(TestCase):
    def test_production_environment_is_not_inherited(self):
        observed = discovery_environment({
            "JOBSIFT_PERSISTENCE_BACKEND": "postgres",
            "NEON_DATABASE_URL": "not-a-real-secret",
            "GOOGLE_APPLICATION_CREDENTIALS": "/not/a/real/path",
            "GITHUB_TOKEN": "not-a-real-token",
            "PATH": "/usr/bin",
        })
        self.assertEqual(observed, {
            "JOBSIFT_PERSISTENCE_BACKEND": "sqlite",
            "PYTHONNOUSERSITE": "1",
            "PATH": "/usr/bin",
        })

    def test_report_only_and_disposable_state(self):
        calls = []

        def launch(args, **kwargs):
            out = Path(args[args.index("--output") + 1])
            db = Path(args[args.index("--database") + 1])
            self.assertEqual(out.parent, db.parent)
            self.assertEqual(kwargs["env"]["JOBSIFT_PERSISTENCE_BACKEND"], "sqlite")
            self.assertNotIn("NEON_DATABASE_URL", kwargs["env"])
            self.assertIn("--skip-discovery", args)
            out.write_text(json.dumps({"discovery": {"status": "skipped"}}))
            calls.append(db.parent)

        with TemporaryDirectory() as folder, patch.dict(os.environ, {"NEON_DATABASE_URL": "fake"}):
            registry = Path(folder) / "base.json"
            registry.write_text("{}")
            result = run_isolated(registry=registry, skip_discovery=True, launch=launch)
        self.assertEqual(result["mode"], "isolated_discovery")
        self.assertIs(result["production_admission"], False)
        self.assertEqual(result["links_published"], 0)
        self.assertFalse(calls[0].exists())

    def test_invalid_budget_prevents_launch(self):
        with self.assertRaises(ValueError):
            run_isolated(max_health_checks=13, launch=lambda *_a, **_k: self.fail("unexpected run"))

    def test_company_discovery_deadline_is_visible_and_offline(self):
        import subprocess

        def launch(args, **kwargs):
            self.assertEqual(kwargs["timeout"], 45)
            self.assertEqual(args[2], "validation.no_neon_discovery.worker")
            raise subprocess.TimeoutExpired(args, 45)

        report = run_isolated(launch=launch)
        self.assertEqual(report["report"]["discovery"]["status"], "timed_out")
        self.assertFalse(report["report"]["health"]["checked_known"])
        self.assertFalse(report["production_admission"])


def test_manual_index_applies_one_query_and_no_retries():
    from datetime import date

    import httpx

    from validation.no_neon_discovery.worker import build_index_sample

    with httpx.Client(trust_env=False) as client:
        collector = build_index_sample(client, object(), delay_seconds=0.25, today=date(2026, 12, 19))
        assert len(collector.queries) == 1
        assert collector.retries == 0
        assert collector.client.timeout.connect == 5
