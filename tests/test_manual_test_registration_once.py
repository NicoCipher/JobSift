from copy import deepcopy
import json
import unittest

from job_scout.delivery_destinations import DELIVERY_FIELDS
from job_scout.manual_test_registration_once import (
    MAX_BODY, OWNER_ID, REF, REPO, REPO_ID, WORKFLOW,
    PreparedSheet, SingleTokenRequest, TOKEN_URI, TOKEN_MAX_BODY, check_scope, private_envelope,
)
from job_scout.operator_clients import provisioning_payload_sha256


def scope():
    sha = "d" * 40
    return {
        "JOBSIFT_MANUAL_REGISTER_PIN_SHA": sha,
        "JOBSIFT_MANUAL_REGISTER_PIN_RUN": "1234",
        "JOBSIFT_MANUAL_REGISTER_PIN_DIGEST": "a" * 64,
        "GITHUB_ACTIONS": "true", "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_REPOSITORY": REPO, "GITHUB_REPOSITORY_ID": REPO_ID,
        "GITHUB_REPOSITORY_OWNER_ID": OWNER_ID, "GITHUB_ACTOR_ID": OWNER_ID,
        "GITHUB_REF": REF, "GITHUB_WORKFLOW_REF": f"{REPO}/{WORKFLOW}@{REF}",
        "GITHUB_SHA": sha, "GITHUB_WORKFLOW_SHA": sha, "GITHUB_RUN_ID": "1234",
        "GITHUB_RUN_ATTEMPT": "1", "GITHUB_ACTOR": "NicoCipher",
        "GITHUB_TRIGGERING_ACTOR": "NicoCipher",
    }


class Response:
    status_code = 200
    headers = {}

    def __init__(self, value):
        self.data = json.dumps(value).encode()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def iter_content(self, chunk_size):
        for idx in range(0, len(self.data), chunk_size):
            yield self.data[idx:idx+chunk_size]


class Session:
    def __init__(self):
        self.metadata = {"spreadsheetId": "new-test", "sheets": [{"properties": {
            "sheetId": 0, "title": "Sheet1", "sheetType": "GRID",
            "gridProperties": {"rowCount": 1000, "columnCount": 26},
        }}]}
        self.values = {"spreadsheetId": "new-test", "valueRanges": [{
            "dataFilters": [{"gridRange": {"sheetId": 0}}],
            "valueRange": {"range": "Sheet1!A1:Z1000", "majorDimension": "ROWS",
                           "values": [list(DELIVERY_FIELDS)]},
        }]}
        self.after = deepcopy(self.metadata)
        self.calls = []
        self.headers = {}

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        assert kwargs["stream"] is True and kwargs["allow_redirects"] is False
        assert url.startswith("https://sheets.googleapis.com/v4/spreadsheets/new-test")
        if len(self.calls) == 1:
            return Response(self.metadata)
        if len(self.calls) == 2:
            assert method == "POST" and url.endswith("/values:batchGetByDataFilter")
            assert kwargs["json"] == {"dataFilters": [{"gridRange": {"sheetId": 0}}],
                                      "majorDimension": "ROWS", "valueRenderOption": "FORMULA"}
            return Response(self.values)
        assert len(self.calls) == 3 and method == "GET"
        return Response(self.after)


class OneShotTests(unittest.TestCase):
    def test_scope_and_exact_private_pin(self):
        current = scope()
        check_scope(current)
        for field in ("GITHUB_SHA", "GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", "GITHUB_ACTOR_ID",
                      "GITHUB_WORKFLOW_REF", "GITHUB_TRIGGERING_ACTOR", "GITHUB_REF", "GITHUB_EVENT_NAME"):
            with self.subTest(field=field), self.assertRaises(ValueError):
                check_scope({**current, field: "different"})
        value = {"request": {}, "service_account_email": "synthetic", "database_host": "synthetic"}
        current.update(
            JOBSIFT_MANUAL_REGISTER_ENVELOPE=json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False),
            JOBSIFT_MANUAL_REGISTER_PIN_DIGEST=provisioning_payload_sha256(value),
        )
        self.assertEqual(private_envelope(current), value)
        with self.assertRaises(ValueError):
            private_envelope({**current, "JOBSIFT_MANUAL_REGISTER_PIN_DIGEST": "0" * 64})

    def test_exact_full_grid(self):
        session = Session()
        prepared = PreparedSheet(session, "new-test", 0, "Sheet1")
        self.assertEqual(prepared.read_rows("new-test", "Sheet1"), [list(DELIVERY_FIELDS)])
        self.assertEqual(len(session.calls), 3)

    def test_full_grid_holds_formula_hidden_partial_rename_and_overflow(self):
        for mode in ("formula", "hidden", "partial", "rename", "overflow", "null", "wrong_id"):
            session = Session()
            matched = session.values["valueRanges"][0]
            values = matched["valueRange"]
            if mode == "formula":
                values["values"].append(['=""'])
            elif mode == "hidden":
                values["values"].append([""] * 9 + ["hidden J"])
            elif mode == "partial":
                matched["dataFilters"][0]["gridRange"]["endColumnIndex"] = 9
            elif mode == "rename":
                session.after["sheets"][0]["properties"]["title"] = "Renamed"
            elif mode == "overflow":
                values["values"].append(["a" * MAX_BODY])
            elif mode == "null":
                values["values"] = None
            elif mode == "wrong_id":
                matched["dataFilters"][0]["gridRange"]["sheetId"] = 1
            with self.subTest(mode=mode), self.assertRaises(ValueError):
                PreparedSheet(session, "new-test", 0, "Sheet1")
            self.assertLessEqual(len(session.calls), 3)

    def test_whole_runner_single_fake_connection_real_disposable_transaction(self):
        from contextlib import contextmanager
        from types import ModuleType, SimpleNamespace
        from unittest.mock import patch
        import sys

        from job_scout.manual_test_registration_once import run_once
        from test_manual_test_registration import ManualPausedRegistrationTests

        fixture = ManualPausedRegistrationTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        request = fixture.request
        request["payload"]["sheet"]["url"] = "new-test"
        request["payload"]["sheet"]["tab"] = "Sheet1"
        request["sheet_id"] = 0
        payload = {"request": request, "service_account_email": "synthetic@example.invalid",
                   "database_host": "db.example.invalid"}
        current = scope()
        current.update(JOBSIFT_MANUAL_REGISTER_ENVELOPE=json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False),
                       JOBSIFT_MANUAL_REGISTER_PIN_DIGEST=provisioning_payload_sha256(payload),
                       NEON_DATABASE_URL="postgresql://db.example.invalid/neondb?sslmode=require",
                       GOOGLE_SERVICE_ACCOUNT_JSON=json.dumps({
                           "type": "service_account", "client_email": payload["service_account_email"],
                           "token_uri": "https://oauth2.googleapis.com/token"}))
        fake = Session()
        calls = []
        raw_commands = []

        class Wrapped:
            def __init__(self, connection):
                self.connection = connection

            def execute(self, sql, params=()):
                raw_commands.append(sql)
                if sql.startswith("SET LOCAL"):
                    return None
                if sql.startswith("SELECT schema_version"):
                    return SimpleNamespace(fetchone=lambda: {"schema_version": "postgres-v1"})
                return self.connection.execute(sql, params)

        @contextmanager
        def connect(*args, **kwargs):
            calls.append("connection")
            self.assertEqual(len(args), 1)
            self.assertEqual(kwargs["connect_timeout"], 5)
            self.assertEqual(kwargs["sslmode"], "verify-full")
            self.assertEqual(kwargs["host"], "db.example.invalid")
            self.assertEqual(kwargs["sslrootcert"], "/etc/ssl/certs/ca-certificates.crt")
            with fixture.repo.connect() as connection:
                yield Wrapped(connection)

        class TokenSession:
            def request(self, method, url, **kwargs):
                calls.append("token")
                assert kwargs["stream"]
                assert kwargs["allow_redirects"] is False
                assert (method, url) == ("POST", TOKEN_URI)
                return Response({"access_token": "synthetic-token"})

        @contextmanager
        def session():
            yield TokenSession() if not calls else fake

        def credentials(config, scopes):
            self.assertEqual(scopes, ["https://www.googleapis.com/auth/spreadsheets.readonly"])
            def refresh(transport):
                response = transport(TOKEN_URI, method="POST", body=b"synthetic-grant")
                self.assertEqual(response.status, 200)
            return SimpleNamespace(refresh=refresh, token="synthetic-token")

        modules = {}
        for name, attrs in {
            "google.oauth2.service_account": {"Credentials": SimpleNamespace(from_service_account_info=credentials)},
            "psycopg": {"connect": connect},
            "psycopg.rows": {"dict_row": object()},
        }.items():
            module = ModuleType(name)
            module.__dict__.update(attrs)
            modules[name] = module

        with patch.dict(sys.modules, modules):
            for key in ("PGHOSTADDR", "PGSERVICE", "PGOPTIONS"):
                with self.subTest(ambient=key), self.assertRaises(ValueError):
                    run_once({**current, key: "untrusted"})
        self.assertEqual(calls, [])
        with (patch.dict(sys.modules, modules),
              patch("job_scout.manual_test_registration_once._isolated_http_session", side_effect=session),
              patch("job_scout.storage.postgres.PostgresConnection", side_effect=lambda obj: obj)):
            self.assertEqual(run_once(current), "REGISTERED_PAUSED_REVIEW_ONLY")
        self.assertEqual(calls, ["token", "connection"])
        self.assertEqual(len(fake.calls), 3)
        self.assertEqual(fixture.counts(), [1, 1, 1, 1, 0, 0, 0])
        self.assertIn("SET LOCAL transaction_timeout='10s'", raw_commands)
        self.assertEqual(raw_commands.count("BEGIN IMMEDIATE"), 1)


    def test_one_token_physical_attempt_no_redirect_retry_or_overflow(self):
        class TokenSession:
            def __init__(self, response):
                self.response = response
                self.calls = []
            def request(self, method, url, **kwargs):
                self.calls.append((method, url, kwargs))
                assert method == "POST" and url == TOKEN_URI
                assert kwargs["allow_redirects"] is False and kwargs["stream"] is True
                return self.response

        good = TokenSession(Response({"access_token": "synthetic"}))
        transport = SingleTokenRequest(good)
        self.assertEqual(transport(TOKEN_URI, method="POST", body=b"jwt").status, 200)
        with self.assertRaises(ValueError):
            transport(TOKEN_URI, method="POST", body=b"jwt")
        self.assertEqual(len(good.calls), 1)
        for mode in ("redirect", "retryable", "oversize"):
            response = Response({"access_token": "a" * (TOKEN_MAX_BODY if mode == "oversize" else 5)})
            if mode == "redirect":
                response.status_code = 302
            elif mode == "retryable":
                response.status_code = 503
            session = TokenSession(response)
            transport = SingleTokenRequest(session)
            with self.subTest(mode=mode), self.assertRaises(ValueError):
                transport(TOKEN_URI, method="POST", body=b"jwt")
            with self.assertRaises(ValueError):
                transport(TOKEN_URI, method="POST", body=b"jwt")
            self.assertEqual(len(session.calls), 1)
        session = TokenSession(Response({}))
        transport = SingleTokenRequest(session)
        with self.assertRaises(ValueError):
            transport("https://wrong.invalid/token", method="POST", body=b"jwt")
        self.assertEqual(session.calls, [])


    def test_http_session_has_no_ambient_proxy_or_retry_and_fixed_ca(self):
        from types import ModuleType, SimpleNamespace
        from unittest.mock import patch
        import sys
        from job_scout.manual_test_registration_once import _isolated_http_session

        mounted = {}
        session = SimpleNamespace(
            trust_env=True, proxies={"https": "untrusted"}, verify=False,
            mount=lambda scheme, adapter: mounted.update({scheme: adapter}),
        )
        requests = ModuleType("requests")
        requests.Session = lambda: session
        adapters = ModuleType("requests.adapters")
        adapters.HTTPAdapter = lambda **kwargs: kwargs
        with patch.dict(sys.modules, {"requests": requests, "requests.adapters": adapters}):
            self.assertIs(_isolated_http_session(), session)
        self.assertFalse(session.trust_env)
        self.assertEqual(session.proxies, {})
        self.assertEqual(session.verify, "/etc/ssl/certs/ca-certificates.crt")
        self.assertEqual(mounted, {"https://": {"max_retries": 0}, "http://": {"max_retries": 0}})
