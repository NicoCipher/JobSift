from copy import deepcopy
import json
import unittest
from urllib.parse import unquote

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
    def __init__(self, sheet_id=0, title="Sheet1"):
        self.sheet_id, self.title = sheet_id, title
        self.content_response = None
        self.content_error = False
        self.metadata = {"spreadsheetId": "new-test", "sheets": [{"properties": {
            "sheetId": sheet_id, "title": title, "sheetType": "GRID",
            "gridProperties": {"rowCount": 1000, "columnCount": 26},
        }}]}
        self.values = {"range": title + "!A1:Z1000", "majorDimension": "ROWS",
                       "values": [list(DELIVERY_FIELDS)]}
        self.after = deepcopy(self.metadata)
        self.calls = []
        self.headers = {}

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        assert kwargs["stream"] is True and kwargs["allow_redirects"] is False
        assert url.startswith("https://sheets.googleapis.com/v4/spreadsheets/new-test")
        assert method == "GET"
        base = "https://sheets.googleapis.com/v4/spreadsheets/new-test"
        if len(self.calls) == 1:
            assert url == base
            return Response(self.metadata)
        if len(self.calls) == 2:
            assert unquote(url) == base + "/values/'" + self.title.replace("'", "''") + "'!A1:Z1000"
            assert kwargs["params"] == {"majorDimension": "ROWS", "valueRenderOption": "FORMULA"}
            assert "json" not in kwargs and "data" not in kwargs
            if self.content_error:
                raise RuntimeError("synthetic private network error")
            return self.content_response or Response(self.values)
        assert len(self.calls) == 3 and url == base
        return Response(self.after)



class OneShotTests(unittest.TestCase):
    def test_scope_and_exact_private_pin(self):
        current = scope()
        check_scope(current)
        for field in ("GITHUB_SHA", "GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", "GITHUB_ACTOR_ID",
                      "GITHUB_WORKFLOW_REF", "GITHUB_TRIGGERING_ACTOR", "GITHUB_REF", "GITHUB_EVENT_NAME"):
            with self.subTest(field=field), self.assertRaises(ValueError):
                check_scope({**current, field: "different"})
        value = {"request": {}, "service_account_email": "synthetic", "database_host": "synthetic", "database_name": "neondb", "database_role": "neondb_owner", "excluded_workbook": "old-test"}
        current.update(
            JOBSIFT_MANUAL_REGISTER_ENVELOPE=json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False),
            JOBSIFT_MANUAL_REGISTER_PIN_DIGEST=provisioning_payload_sha256(value),
        )
        self.assertEqual(private_envelope(current), value)
        with self.assertRaises(ValueError):
            private_envelope({**current, "JOBSIFT_MANUAL_REGISTER_PIN_DIGEST": "0" * 64})

    def test_database_target_reasons_and_dedicated_secret_no_fallback(self):
        from unittest.mock import patch
        from job_scout.manual_test_registration_once import RegistrationTrace, _validated_database_target

        host = "db.example.invalid"
        base = f"postgresql://neondb_owner:fixture-pass@{host}/neondb"
        secret = "JOBSIFT_MANUAL_REGISTER_DIRECT_DSN"
        cases = [
            ({}, "DSN_MISSING"),
            ({"NEON_DATABASE_URL": base}, "DSN_MISSING"),
            ({secret: ""}, "DSN_MISSING"),
            ({secret: base + " "}, "DSN_MALFORMED"),
            ({secret: base.replace("fixture-pass", "%zz")}, "DSN_MALFORMED"),
            ({secret: base.replace("postgresql", "https")}, "SCHEME"),
            ({secret: base.replace(host, "db-pooler.example.invalid")}, "HOST"),
            ({secret: base.rsplit("/", 1)[0] + "/other"}, "PATH"),
            ({secret: base.rsplit("/", 1)[0].replace("neondb_owner", "jobsift_owner") + "/jobsift"}, "ROLE"),
            ({secret: base.replace("neondb_owner", "other_role")}, "ROLE"),
            ({secret: base.replace(host, host + ":5433")}, "PORT"),
            ({secret: base.replace(host, host + ":bad")}, "PORT"),
            ({secret: base + "#"}, "FRAGMENT"),
            ({secret: f"postgresql://{host}/neondb"}, "AUTH"),
            ({secret: base.replace(":fixture-pass@", ":@")}, "AUTH"),
            ({secret: base.replace("fixture-pass", "%00")}, "AUTH"),
            ({secret: base + "?hostaddr=127.0.0.1"}, "OPTION_KEYS"),
            ({secret: base + "?sslmode=require&sslmode=verify-full"}, "OPTION_DUPLICATES"),
            ({secret: base + "?channel_binding="}, "OPTION_BLANK"),
            ({secret: base + "?sslmode=require&channel_binding"}, "DSN_MALFORMED"),
            ({secret: base + "?sslmode=disable"}, "OPTION_VALUES"),
            ({secret: base + "?channel_binding=disable"}, "OPTION_VALUES"),
            ({secret: base, "PGSERVICE": "untrusted"}, "AMBIENT_PG"),
        ]
        with patch.dict("os.environ", {}, clear=True):
            for env, reason in cases:
                with self.subTest(reason=reason):
                    trace = RegistrationTrace()
                    with self.assertRaisesRegex(ValueError, "^database target held$"):
                        _validated_database_target(env, expected_host=host, expected_database="neondb", expected_role="neondb_owner", trace=trace)
                    self.assertEqual(trace.stage, "DATABASE_TARGET_" + reason)
            for dsn, password, channel_binding in (
                (base, "fixture-pass", "prefer"),
                (base.rsplit("/", 1)[0] + "/jobsift", "fixture-pass", "prefer"),
                (base + "?sslmode=require&channel_binding=require", "fixture-pass", "require"),
                (base.replace(host, host + ":5432").replace("fixture-pass", "fixture%40pass"), "fixture@pass", "prefer"),
            ):
                self.assertEqual(_validated_database_target(
                    {secret: dsn, "NEON_DATABASE_URL": "must-not-use"}, expected_host=host,
                    expected_database="neondb", expected_role="neondb_owner", trace=RegistrationTrace(),
                ), {"host": host, "port": 5432, "dbname": "neondb", "user": "neondb_owner",
                    "password": password, "sslmode": "verify-full",
                    "sslrootcert": "/etc/ssl/certs/ca-certificates.crt", "channel_binding": channel_binding})
            for database_name, role in (("jobsift", "neondb_owner"), ("neondb", "jobsift_owner")):
                trace = RegistrationTrace()
                with self.assertRaises(ValueError):
                    _validated_database_target({secret: base}, expected_host=host, expected_database=database_name,
                                               expected_role=role, trace=trace)
                self.assertEqual(trace.stage, "DATABASE_TARGET_PIN")
            trace = RegistrationTrace()
            with patch("job_scout.manual_test_registration_once.os.access", return_value=False), self.assertRaises(ValueError):
                _validated_database_target({secret: base}, expected_host=host, expected_database="neondb", expected_role="neondb_owner", trace=trace)
            self.assertEqual(trace.stage, "DATABASE_TARGET_CA")
            trace = RegistrationTrace()
            with patch.dict("os.environ", {"PGHOSTADDR": "untrusted"}), self.assertRaises(ValueError):
                _validated_database_target({secret: base}, expected_host=host, expected_database="neondb", expected_role="neondb_owner", trace=trace)
            self.assertEqual(trace.stage, "DATABASE_TARGET_AMBIENT_PG")

    def test_exact_full_grid(self):
        # GET is bounded to exact quoted A1 full grid, while numeric identity
        # is proven by both surrounding metadata responses.
        for sheet_id in (0, 173839282):
            for title in ("Sheet1", "Owner's jobs"):
                for quoted_response in (False, True):
                    session = Session(sheet_id, title)
                    if quoted_response:
                        session.values["range"] = "'" + title.replace("'", "''") + "'!A1:Z1000"
                    prepared = PreparedSheet(session, "new-test", sheet_id, title)
                    self.assertEqual(prepared.read_rows("new-test", title), [list(DELIVERY_FIELDS)])
                    self.assertEqual([call[0] for call in session.calls], ["GET"] * 3)

    def test_full_grid_holds_formula_hidden_partial_rename_and_overflow(self):
        from job_scout.manual_test_registration_once import RegistrationTrace

        for mode, reason in (
            ("formula", "HEADER"), ("hidden", "HEADER"), ("partial", "RANGE"), ("rename", "RECHECK"),
            ("overflow", "BODY"), ("null", "HEADER"), ("missing_values", "HEADER"),
            ("wrong_id_before", "METADATA"), ("wrong_id_after", "RECHECK"),
            ("bool_id_before", "METADATA"), ("extra_tab_before", "METADATA"),
            ("extra_tab_after", "RECHECK"), ("wrong_file_before", "METADATA"), ("wrong_file_after", "RECHECK"),
            ("short_grid_before", "METADATA"), ("expanded_grid_after", "RECHECK"),
            ("wrong_title", "RANGE"), ("unbounded_range", "RANGE"), ("bad_range_type", "RANGE"),
            ("extra_field", "RANGE"), ("wrong_dimension", "RANGE"), ("transport", "TRANSPORT"),
            ("http_400", "HTTP_400"), ("http_401", "HTTP_401"), ("http_403", "HTTP_403"),
            ("http_404", "HTTP_404"), ("http_429", "HTTP_429"), ("http_503", "HTTP_OTHER"),
            ("encoding", "BODY"), ("json", "JSON"), ("duplicate_json", "JSON"),
        ):
            session = Session()
            values = session.values
            if mode == "formula":
                values["values"].append(['=""'])
            elif mode == "hidden":
                values["values"].append([""] * 9 + ["hidden J"])
            elif mode == "partial":
                values["range"] = "Sheet1!A1:I1"
            elif mode == "rename":
                session.after["sheets"][0]["properties"]["title"] = "Renamed"
            elif mode == "overflow":
                values["values"].append(["a" * MAX_BODY])
            elif mode == "null":
                values["values"] = None
            elif mode == "missing_values":
                del values["values"]
            elif mode == "wrong_id_before":
                session.metadata["sheets"][0]["properties"]["sheetId"] = 1
            elif mode == "wrong_id_after":
                session.after["sheets"][0]["properties"]["sheetId"] = 1
            elif mode == "bool_id_before":
                session.metadata["sheets"][0]["properties"]["sheetId"] = False
            elif mode == "extra_tab_before":
                session.metadata["sheets"].append({"properties": {"sheetId": 5, "title": "Other"}})
            elif mode == "extra_tab_after":
                session.after["sheets"].append({"properties": {"sheetId": 5, "title": "Other"}})
            elif mode == "wrong_file_before":
                session.metadata["spreadsheetId"] = "wrong"
            elif mode == "wrong_file_after":
                session.after["spreadsheetId"] = "wrong"
            elif mode == "short_grid_before":
                session.metadata["sheets"][0]["properties"]["gridProperties"]["columnCount"] = 9
            elif mode == "expanded_grid_after":
                session.after["sheets"][0]["properties"]["gridProperties"]["rowCount"] = 1001
            elif mode == "wrong_title":
                values["range"] = "Other!A1:Z1000"
            elif mode == "unbounded_range":
                values["range"] = "Sheet1!A:Z"
            elif mode == "bad_range_type":
                values["range"] = []
            elif mode == "extra_field":
                values["spreadsheetId"] = "wrong"
            elif mode == "wrong_dimension":
                values["majorDimension"] = "COLUMNS"
            elif mode == "transport":
                session.content_error = True
            else:
                response = Response(session.values)
                if mode.startswith("http_"):
                    response.status_code = int(mode.removeprefix("http_"))
                elif mode == "encoding":
                    response.headers = {"Content-Encoding": "gzip"}
                elif mode == "json":
                    response.data = b"invalid json"
                elif mode == "duplicate_json":
                    response.data = b'{"range":"Other!A1:Z1000","range":"Sheet1!A1:Z1000"}'
                session.content_response = response
            trace = RegistrationTrace()
            with self.subTest(mode=mode), self.assertRaises(ValueError):
                PreparedSheet(session, "new-test", 0, "Sheet1", trace=trace)
            expected = "SHEET_" + reason if reason in {"METADATA", "RECHECK"} else "SHEET_CONTENT_" + reason
            self.assertEqual(trace.stage, expected)
            self.assertEqual(len(session.calls), 1 if reason == "METADATA" else 3 if reason == "RECHECK" else 2)

    def test_whole_runner_single_fake_connection_real_disposable_transaction(self):
        self._whole_runner()

    def test_lost_commit_ack_publishes_no_receipt_and_never_retries(self):
        self._whole_runner(lose_ack=True)

    def test_readback_contradiction_rolls_back_and_publishes_no_receipt(self):
        self._whole_runner(tamper=True)

    def _whole_runner(self, *, lose_ack=False, tamper=False):
        from contextlib import contextmanager, redirect_stdout
        from io import StringIO
        import base64
        from hashlib import sha256
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        from types import ModuleType, SimpleNamespace
        from unittest.mock import patch
        import sys

        from job_scout.manual_test_registration_once import RegistrationTrace, main, run_once
        from job_scout.operator_provisioning import register_prepared_paused_client
        from test_paused_registration_core import PausedRegistrationTests

        fixture = PausedRegistrationTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        request = deepcopy(fixture.request)
        request["payload"]["sheet"]["url"] = "new-test"
        request["payload"]["sheet"]["tab"] = "Sheet1"
        request["sheet_id"] = 0
        request["header_sha256"] = sha256(json.dumps(list(DELIVERY_FIELDS), ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
        request["payload"]["criteria"]["freshness_hours"] = 72
        payload = {"request": request, "service_account_email": "synthetic@example.invalid",
                   "database_host": "db.example.invalid", "database_name": "neondb",
                   "database_role": "neondb_owner", "excluded_workbook": "old-test"}
        current = scope()
        current.update(JOBSIFT_MANUAL_REGISTER_ENVELOPE=json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False),
                       JOBSIFT_MANUAL_REGISTER_PIN_DIGEST=provisioning_payload_sha256(payload),
                       JOBSIFT_MANUAL_REGISTER_DIRECT_DSN="postgresql://neondb_owner:fixture-pass@db.example.invalid/jobsift?sslmode=require",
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
            self.assertEqual(args, ())
            self.assertEqual(kwargs["dbname"], "neondb")
            self.assertEqual(kwargs["user"], "neondb_owner")
            self.assertEqual(kwargs["password"], "fixture-pass")
            self.assertEqual(kwargs["channel_binding"], "prefer")
            self.assertEqual(kwargs["connect_timeout"], 5)
            self.assertEqual(kwargs["sslmode"], "verify-full")
            self.assertEqual(kwargs["host"], "db.example.invalid")
            self.assertEqual(kwargs["sslrootcert"], "/etc/ssl/certs/ca-certificates.crt")
            with fixture.raw.connect() as connection:
                yield Wrapped(connection)
            if lose_ack:
                # Local commit really succeeded, but the caller cannot know.
                raise RuntimeError("synthetic lost commit acknowledgement")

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

        key = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
        output = StringIO()
        current["JOBSIFT_PROVISIONING_KEY"] = key
        with patch.dict(sys.modules, modules), patch.dict("os.environ", current):
            for name in ("PGHOSTADDR", "PGSERVICE", "PGOPTIONS"):
                trace = RegistrationTrace()
                with self.subTest(ambient=name), self.assertRaises(ValueError):
                    run_once({**current, name: "untrusted"}, trace=trace)
                self.assertEqual(trace.stage, "DATABASE_TARGET_AMBIENT_PG")
            # Exact valid protected request and old DSN are not sufficient
            # when the dedicated direct binding is absent or a pooler.
            trace = RegistrationTrace()
            wrong = dict(current)
            wrong["NEON_DATABASE_URL"] = wrong.pop("JOBSIFT_MANUAL_REGISTER_DIRECT_DSN")
            with self.assertRaises(ValueError):
                run_once(wrong, trace=trace)
            self.assertEqual(trace.stage, "DATABASE_TARGET_DSN_MISSING")
            with self.assertRaises(ValueError):
                run_once({**current, "JOBSIFT_MANUAL_REGISTER_DIRECT_DSN": current[
                    "JOBSIFT_MANUAL_REGISTER_DIRECT_DSN"].replace("db.example.invalid", "db-pooler.example.invalid")},
                    trace=trace)
            self.assertEqual(trace.stage, "DATABASE_TARGET_HOST")
            for wrong_dsn, reason in (
                (current["JOBSIFT_MANUAL_REGISTER_DIRECT_DSN"].replace("neondb_owner", "jobsift_owner"), "ROLE"),
                (current["JOBSIFT_MANUAL_REGISTER_DIRECT_DSN"].replace("/jobsift", "/other"), "PATH"),
                (current["JOBSIFT_MANUAL_REGISTER_DIRECT_DSN"] + "&hostaddr=127.0.0.1", "OPTION_KEYS"),
            ):
                with self.assertRaises(ValueError):
                    run_once({**current, "JOBSIFT_MANUAL_REGISTER_DIRECT_DSN": wrong_dsn}, trace=trace)
                self.assertEqual(trace.stage, "DATABASE_TARGET_" + reason)
        self.assertEqual(calls, [])
        self.assertEqual(fake.calls, [])
        self.assertEqual(fixture.counts(), [0] * 7)

        def register(repository, **kwargs):
            result = register_prepared_paused_client(repository, **kwargs)
            if tamper:
                repository.connection.execute("UPDATE client_delivery_profiles SET status='active'")
            return result

        with (patch.dict(sys.modules, modules), patch.dict("os.environ", current),
              patch("job_scout.manual_test_registration_once._isolated_http_session", side_effect=session),
              patch("job_scout.manual_test_registration_once.register_prepared_paused_client", side_effect=register),
              patch("job_scout.storage.postgres.PostgresConnection", side_effect=lambda obj: obj),
              redirect_stdout(output)):
            if lose_ack or tamper:
                with self.assertRaises(SystemExit):
                    main()
            else:
                main()
        self.assertEqual(calls, ["token", "connection"])
        self.assertEqual(len(fake.calls), 3)
        self.assertEqual(fixture.counts(), [0] * 7 if tamper else [1, 1, 1, 1, 0, 0, 0])
        self.assertIn("SET LOCAL transaction_timeout='10s'", raw_commands)
        self.assertEqual(raw_commands.count("BEGIN IMMEDIATE"), 1)
        self.assertEqual(sum("WHERE r.request_id=? LIMIT 2" in sql for sql in raw_commands), 1)
        lines = output.getvalue().splitlines()
        if lose_ack or tamper:
            self.assertEqual(lines, [
                "MANUAL_REGISTRATION_STAGE=" + ("COMMIT_UNCONFIRMED" if lose_ack else "RECEIPT_PROJECTION"),
                "MANUAL_REGISTRATION=HELD_OR_UNCONFIRMED_NO_RETRY",
            ])
        else:
            self.assertEqual(len(lines), 2)
            self.assertEqual(lines[1], "MANUAL_REGISTRATION=REGISTERED_PAUSED_REVIEW_ONLY")
            marker = "JOBSIFT_PAUSED_REGISTRATION_RECEIPT_CIPHERTEXT="
            self.assertTrue(lines[0].startswith(marker))
            self.assertNotIn("new-test", output.getvalue())
            self.assertNotIn(request["payload"]["client_name"], output.getvalue())
            version, iv, body, tag = lines[0][len(marker):].split(".")
            self.assertEqual(version, "v1")
            def decode(v):
                return base64.urlsafe_b64decode(v + "=" * (-len(v) % 4))
            receipt = json.loads(AESGCM(bytes(32)).decrypt(decode(iv), decode(body) + decode(tag), None))
            self.assertEqual(receipt["request_id"], request["request_id"])
            self.assertEqual(receipt["request_sha256"], provisioning_payload_sha256(request))
            self.assertEqual(receipt["run_id"], current["GITHUB_RUN_ID"])
            self.assertEqual(receipt["head_sha"], current["GITHUB_SHA"])
            self.assertFalse(receipt["catalogue_complete"])
            self.assertFalse(receipt["controls_available"])
            self.assertEqual(receipt["result"]["profile_status"], "paused")
            self.assertEqual(receipt["result"]["spreadsheet_id"], "new-test")
            self.assertEqual(receipt["result"]["sheet_id"], 0)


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

    def test_failure_stage_diagnostic_never_prints_exception_or_private_data(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from unittest.mock import patch
        from job_scout.manual_test_registration_once import STAGES, main

        for stage in STAGES:
            def fail(env, *, trace):
                trace.mark(stage)
                raise ValueError("private sensitive failure placeholder")
            output = StringIO()
            with self.subTest(stage=stage), patch(
                "job_scout.manual_test_registration_once.run_once", side_effect=fail
            ), redirect_stdout(output), self.assertRaises(SystemExit):
                main()
            self.assertEqual(output.getvalue().splitlines(), [
                "MANUAL_REGISTRATION_STAGE=" + stage,
                "MANUAL_REGISTRATION=HELD_OR_UNCONFIRMED_NO_RETRY",
            ])

    def test_real_sheet_trace_distinguishes_metadata_content_and_recheck(self):
        from job_scout.manual_test_registration_once import RegistrationTrace
        for mode, expected in (("metadata", "SHEET_METADATA"), ("hidden", "SHEET_CONTENT_HEADER"),
                               ("rename", "SHEET_RECHECK")):
            session = Session()
            trace = RegistrationTrace()
            if mode == "metadata":
                session.metadata["spreadsheetId"] = "wrong"
            elif mode == "hidden":
                session.values["values"].append(["hidden"])
            else:
                session.after["sheets"][0]["properties"]["title"] = "renamed"
            with self.subTest(mode=mode), self.assertRaises(ValueError):
                PreparedSheet(session, "new-test", 0, "Sheet1", trace=trace)
            self.assertEqual(trace.stage, expected)
