"""Explicit scoped preparation must hold before repository or network."""
import base64
import hashlib
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from job_scout import source_discovery
from job_scout.deferred_review_store import PrivateReviewUnavailable
from job_scout.publication_grant_policy import load_publication_grant_bytes
from job_scout.teamtailor_discovery_preparation import (
    PinpointPreparationGrant,
    TeamtailorPreparationGrant,
)

NOW = datetime(2026, 12, 25, 8, 43, tzinfo=UTC)


class GuardedPublicationPreconnectTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        root = Path(self.directory.name)
        self.args = {"database": root/"disposable.sqlite", "base_registry_path": root/"registry.json",
                     "output": root/"report.json", "now": NOW, "enable_headcountlabs": True}
        policy = {"version":"publication-preparation-v1", "grant_id":str(uuid4()),
                  "client_id":"synthetic-client", "profile_id":"synthetic-profile",
                  "destination_id":"synthetic-destination", "brief_sha256":"a"*64,
                  "destination_sha256":"b"*64, "provider_boards":[["teamtailor",["fictional"]]],
                  "expires_at":(NOW+timedelta(minutes=30)).isoformat(), "max_requests":3}
        raw = json.dumps(policy).encode()
        self.grant = load_publication_grant_bytes(raw, hashlib.sha256(raw).hexdigest(),
            database=self.args["database"], output=self.args["output"],
            client_id=policy["client_id"], profile_id=policy["profile_id"], now=NOW)
        self.binding = (policy["client_id"], policy["profile_id"], b"x"*32)

    def test_each_explicit_grant_holds_before_repository_or_request(self):
        g = self.grant
        scope = (g.config, g.client_id, g.profile_id, g.brief_sha256,
                 g.destination_sha256, frozenset({"fictional"}), g.expires_at, g.max_requests)
        for flag, grant in (
            ("publication_preparation_grant", g),
            ("teamtailor_publication_grant", TeamtailorPreparationGrant(*scope)),
            ("pinpoint_publication_grant", PinpointPreparationGrant(*scope)),
        ):
            with (self.subTest(flag=flag),
                  patch.dict(os.environ, {"JOBSIFT_SHARED_INDEX_GUARD":"true"}),
                  patch.object(source_discovery, "create_repository", side_effect=RuntimeError("repository boundary")) as repo,
                  patch.object(source_discovery.httpx, "Client", side_effect=AssertionError("network client")) as http,
                  patch.object(source_discovery.SourceDiscoveryStore, "claim_publication_grant",
                               side_effect=AssertionError("grant claim")) as claim):
                with self.assertRaises(PrivateReviewUnavailable):
                    source_discovery.run_once(**self.args, deferred_review_binding=self.binding, **{flag:grant})
                repo.assert_not_called()
                http.assert_not_called()
                claim.assert_not_called()
        self.assertFalse(self.args["database"].exists())
        self.assertFalse(self.args["output"].exists())

    def test_default_off_and_ordinary_guarded_path_still_reach_repository_boundary(self):
        for guard, extra in (
            ("false", {"deferred_review_binding":self.binding, "publication_preparation_grant":self.grant}),
            ("true", {}),
        ):
            with (self.subTest(guard=guard), patch.dict(os.environ, {"JOBSIFT_SHARED_INDEX_GUARD":guard}),
                  patch.object(source_discovery, "create_repository", side_effect=RuntimeError("repository boundary")) as repo):
                with self.assertRaises((RuntimeError, PrivateReviewUnavailable)):
                    source_discovery.run_once(**self.args, **extra)
                repo.assert_called_once_with(self.args["database"])

    def test_cli_explicit_guard_holds_before_loading_private_policy(self):
        argv = ["source_discovery", "run", "--database", str(self.args["database"]),
                "--base-registry", str(self.args["base_registry_path"]), "--output", str(self.args["output"]),
                "--enable-headcountlabs", "--private-deferred-review-client", self.binding[0],
                "--private-deferred-review-profile", self.binding[1],
                "--publication-preparation-policy", str(self.args["database"].parent/"missing-policy.json"),
                "--publication-preparation-sha256", "a"*64]
        # A protected key value is synthetic; loader must never see it.
        with (patch("sys.argv", argv),
              patch.dict(os.environ, {"JOBSIFT_SHARED_INDEX_GUARD":"true",
                  "JOBSIFT_PROVISIONING_KEY":base64.urlsafe_b64encode(b"x"*32).decode().rstrip("=")}),
              patch("job_scout.publication_grant_policy.load_publication_grant",
                    side_effect=AssertionError("private policy loader")) as loader,
              patch.object(source_discovery, "run_once", side_effect=AssertionError("run")) as run,
              redirect_stderr(io.StringIO())):
            with self.assertRaises(SystemExit) as held:
                source_discovery.main()
            self.assertEqual(held.exception.code, 2)
            loader.assert_not_called()
            run.assert_not_called()

    def test_cli_guard_off_keeps_existing_explicit_policy_route(self):
        argv = ["source_discovery", "run", "--database", str(self.args["database"]),
                "--base-registry", str(self.args["base_registry_path"]), "--output", str(self.args["output"]),
                "--enable-headcountlabs", "--private-deferred-review-client", self.binding[0],
                "--private-deferred-review-profile", self.binding[1],
                "--publication-preparation-policy", str(self.args["database"].parent/"synthetic-policy.json"),
                "--publication-preparation-sha256", "a"*64]
        with (patch("sys.argv", argv),
              patch.dict(os.environ, {"JOBSIFT_SHARED_INDEX_GUARD":"false",
                  "JOBSIFT_PROVISIONING_KEY":base64.urlsafe_b64encode(b"x"*32).decode().rstrip("=")}),
              patch("job_scout.publication_grant_policy.load_publication_grant", return_value=self.grant) as loader,
              patch.object(source_discovery, "run_once", return_value={}) as run,
              redirect_stdout(io.StringIO())):
            source_discovery.main()
            loader.assert_called_once()
            run.assert_called_once()
            self.assertIs(run.call_args.kwargs["publication_preparation_grant"], self.grant)

    def test_cli_ordinary_guarded_still_dispatches_existing_runner(self):
        argv = ["source_discovery", "run", "--database", str(self.args["database"]),
                "--base-registry", str(self.args["base_registry_path"]), "--output", str(self.args["output"]),
                "--enable-headcountlabs"]
        with (patch("sys.argv", argv), patch.dict(os.environ, {"JOBSIFT_SHARED_INDEX_GUARD":"true"}),
              patch.object(source_discovery, "run_once", return_value={}) as run,
              redirect_stdout(io.StringIO())):
            source_discovery.main()
            run.assert_called_once()
            self.assertIsNone(run.call_args.kwargs["publication_preparation_grant"])
