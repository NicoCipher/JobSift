"""Temporary protected manual registration runner; NEVER a production launcher.

The separate owner-approved manual exception is deliberately not a shared
transfer-budget issuer. One independently pinned protected attempt only.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from types import SimpleNamespace
from urllib.parse import parse_qs, unquote, urlsplit

from job_scout.delivery_destinations import (
    DELIVERY_FIELDS, ClientSheetDestination, destination_config_sha, spreadsheet_id_from_value,
)
from job_scout.delivery_profiles import delivery_profile_control_id
from job_scout.operator_provisioning import (
    PausedClientRegistration, _client_id, _encrypt_result, _search_brief, register_prepared_paused_client,
)
from job_scout.operator_clients import brief_sha256, provisioning_payload_sha256

REPO = "NicoCipher/JobSift"
REF = "refs/heads/diagnostic/manual-direct-registration-dec26"
WORKFLOW = ".github/workflows/operator-client-provision.yml"
OWNER_ID = "155632225"
REPO_ID = "1356268330"
MAX_BODY = 128 * 1024
TOKEN_MAX_BODY = 32 * 1024
TOKEN_URI = "https://oauth2.googleapis.com/token"
SYSTEM_CA = "/etc/ssl/certs/ca-certificates.crt"
STAGES = frozenset({
    "RUNNER_INIT", "RUN_SCOPE", "PRIVATE_PIN", "PRIVATE_REQUEST", "WORKER_TARGET",
    "DATABASE_TARGET", "RUNTIME_IMPORT", "TOKEN", "SHEET_METADATA", "SHEET_CONTENT",
    "SHEET_RECHECK", "DATABASE_CONNECT", "DATABASE_PREFLIGHT", "REGISTRATION_TRANSACTION",
    "RECEIPT_PROJECTION", "COMMIT_UNCONFIRMED",
    "SHEET_CONTENT_TRANSPORT", "SHEET_CONTENT_HTTP", "SHEET_CONTENT_BODY",
    "SHEET_CONTENT_JSON", "SHEET_CONTENT_FILTER", "SHEET_CONTENT_GRID",
    "SHEET_CONTENT_RANGE", "SHEET_CONTENT_HEADER",
    "DATABASE_TARGET_AMBIENT_PG", "DATABASE_TARGET_CA",
    "DATABASE_TARGET_DSN_MISSING", "DATABASE_TARGET_DSN_MALFORMED",
    "DATABASE_TARGET_SCHEME", "DATABASE_TARGET_HOST", "DATABASE_TARGET_PATH",
    "DATABASE_TARGET_PORT", "DATABASE_TARGET_FRAGMENT", "DATABASE_TARGET_AUTH",
    "DATABASE_TARGET_PIN", "DATABASE_TARGET_ROLE",
    "DATABASE_TARGET_OPTION_KEYS", "DATABASE_TARGET_OPTION_DUPLICATES",
    "DATABASE_TARGET_OPTION_BLANK", "DATABASE_TARGET_OPTION_VALUES",
})


class RegistrationTrace:
    """One categorical boundary, no exception values or private metadata."""

    def __init__(self):
        self.stage = "RUNNER_INIT"

    def mark(self, stage):
        if stage not in STAGES:
            raise ValueError("invalid registration diagnostic stage")
        self.stage = stage



def check_scope(env):
    expected_sha = env.get("JOBSIFT_MANUAL_REGISTER_PIN_SHA", "")
    expected_run = env.get("JOBSIFT_MANUAL_REGISTER_PIN_RUN", "")
    fixed = {
        "GITHUB_ACTIONS": "true",
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_REPOSITORY": REPO,
        "GITHUB_REPOSITORY_ID": REPO_ID,
        "GITHUB_REPOSITORY_OWNER_ID": OWNER_ID,
        "GITHUB_ACTOR_ID": OWNER_ID,
        "GITHUB_REF": REF,
        "GITHUB_WORKFLOW_REF": f"{REPO}/{WORKFLOW}@{REF}",
        "GITHUB_SHA": expected_sha,
        "GITHUB_WORKFLOW_SHA": expected_sha,
        "GITHUB_RUN_ID": expected_run,
        "GITHUB_RUN_ATTEMPT": "1",
    }
    if (
        not re.fullmatch(r"[0-9a-f]{40}", expected_sha)
        or not re.fullmatch(r"[1-9][0-9]{0,19}", expected_run)
        or not re.fullmatch(r"[0-9a-f]{64}", env.get("JOBSIFT_MANUAL_REGISTER_PIN_DIGEST", ""))
        or any(env.get(key) != value for key, value in fixed.items())
        or env.get("GITHUB_ACTOR", "").casefold() != "nicocipher"
        or env.get("GITHUB_TRIGGERING_ACTOR", "").casefold() != "nicocipher"
    ):
        raise ValueError("manual registration admission held")


def private_envelope(env):
    # This is a protected environment secret encrypted at rest by GitHub,
    # not an application AES envelope. Require exact bytes, not equivalent
    # reparsing, and never expose the private input in public workflow inputs.
    raw = env["JOBSIFT_MANUAL_REGISTER_ENVELOPE"]
    if len(raw.encode()) > 32_768:
        raise ValueError("invalid private envelope")
    value = json.loads(raw)
    if (
        not isinstance(value, dict)
        or set(value) != {"request", "service_account_email", "database_host",
                       "database_name", "database_role", "excluded_workbook"}
        or json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False) != raw
        or provisioning_payload_sha256(value) != env["JOBSIFT_MANUAL_REGISTER_PIN_DIGEST"]
    ):
        raise ValueError("private registration pin mismatch")
    return value


def _content_held(trace, category):
    if trace is not None:
        trace.mark("SHEET_CONTENT_" + category)
    raise ValueError("worksheet content unconfirmed") from None


def _bounded_bytes(response, cap, *, content_trace=None):
    if response.status_code != 200:
        if content_trace is not None:
            _content_held(content_trace, "HTTP")
        raise ValueError("private transport held")
    if response.headers.get("Content-Encoding", "identity") != "identity":
        if content_trace is not None:
            _content_held(content_trace, "BODY")
        raise ValueError("private transport held")
    content = bytearray()
    for chunk in response.iter_content(chunk_size=4096):
        if len(content) + len(chunk) > cap:
            if content_trace is not None:
                _content_held(content_trace, "BODY")
            raise ValueError("private response too large")
        content.extend(chunk)
    return bytes(content)


def _isolated_http_session():
    import requests
    from requests.adapters import HTTPAdapter

    session = requests.Session()
    session.trust_env = False
    session.proxies.clear()
    session.verify = SYSTEM_CA
    session.mount("https://", HTTPAdapter(max_retries=0))
    session.mount("http://", HTTPAdapter(max_retries=0))
    return session


class SingleTokenRequest:
    """google-auth refresh transport: at most one attempted physical token POST."""

    def __init__(self, session):
        self.session = session
        self.attempted = False

    def __call__(self, url, method="GET", body=None, headers=None, timeout=None, **kwargs):
        if (self.attempted or url != TOKEN_URI or method != "POST" or kwargs
                or not isinstance(body, (bytes, str)) or len(body) > TOKEN_MAX_BODY):
            raise ValueError("service-account token request held")
        self.attempted = True
        with self.session.request(
            "POST", TOKEN_URI, data=body, timeout=(5, 5), stream=True,
            allow_redirects=False,
            headers={"Accept-Encoding": "identity", "Content-Type": "application/x-www-form-urlencoded"},
        ) as response:
            data = _bounded_bytes(response, TOKEN_MAX_BODY)
            return SimpleNamespace(status=200, headers=dict(response.headers), data=data)


def _bounded_json(session, method, url, *, content_trace=None, **kwargs):
    def unique_pairs(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate worksheet response field")
            result[key] = value
        return result

    def reject_constant(_):
        raise ValueError("invalid worksheet JSON constant")

    try:
        with session.request(method, url, timeout=(5, 5), stream=True, allow_redirects=False,
                             headers={"Accept-Encoding": "identity"}, **kwargs) as response:
            body = _bounded_bytes(response, MAX_BODY, content_trace=content_trace)
            try:
                value = json.loads(body, object_pairs_hook=unique_pairs, parse_constant=reject_constant)
                if not isinstance(value, dict):
                    raise ValueError("worksheet response invalid")
                return value
            except (ValueError, UnicodeError, RecursionError):
                if content_trace is not None:
                    _content_held(content_trace, "JSON")
                raise ValueError("worksheet response invalid") from None
    except Exception:
        if content_trace is not None and content_trace.stage == "SHEET_CONTENT":
            _content_held(content_trace, "TRANSPORT")
        raise


class PreparedSheet:
    """Immutable, exact full-grid response; no network or mutation after preflight."""
    def __init__(self, session, spreadsheet, sheet_id, title, *, trace=None):
        self.spreadsheet, self.sheet_id, self.title = spreadsheet, sheet_id, title
        if type(sheet_id) is not int or sheet_id < 0 or not isinstance(title, str) or not title:
            raise ValueError("invalid worksheet scope")
        url = f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet}"
        params = {"fields": "spreadsheetId,sheets(properties(sheetId,title,sheetType,gridProperties(rowCount,columnCount)))"}

        def metadata():
            response = _bounded_json(session, "GET", url, params=params)
            expected = {"spreadsheetId": spreadsheet, "sheets": [{"properties": {
                "sheetId": sheet_id, "title": title, "sheetType": "GRID",
                "gridProperties": {"rowCount": 1000, "columnCount": 26},
            }}]}
            if (response != expected
                    or type(response["sheets"][0]["properties"]["sheetId"]) is not int
                    or type(response["sheets"][0]["properties"]["gridProperties"]["rowCount"]) is not int
                    or type(response["sheets"][0]["properties"]["gridProperties"]["columnCount"]) is not int):
                raise ValueError("worksheet identity/grid changed")

        if trace is not None:
            trace.mark("SHEET_METADATA")
        metadata()
        if trace is not None:
            trace.mark("SHEET_CONTENT")
        # Read the exact complete 1000 x 26 numeric grid already confirmed
        # by metadata, not a title-selected sheet or a narrower row range.
        bounds = {"startRowIndex": 0, "endRowIndex": 1000,
                  "startColumnIndex": 0, "endColumnIndex": 26}
        filt = {"gridRange": {"sheetId": sheet_id, **bounds}}
        data = _bounded_json(session, "POST", url + "/values:batchGetByDataFilter", content_trace=trace, json={
            "dataFilters": [filt], "majorDimension": "ROWS", "valueRenderOption": "FORMULA",
        })
        if data.get("spreadsheetId") != spreadsheet or not isinstance(data.get("valueRanges"), list) or len(data["valueRanges"]) != 1:
            _content_held(trace, "FILTER")
        match = data["valueRanges"][0]
        if (not isinstance(match, dict) or not isinstance(match.get("dataFilters"), list)
                or len(match["dataFilters"]) != 1):
            _content_held(trace, "FILTER")
        echoed = match["dataFilters"][0]
        if not isinstance(echoed, dict) or set(echoed) != {"gridRange"}:
            _content_held(trace, "FILTER")
        grid = echoed["gridRange"]
        # Google documents missing GridRange indexes as unbounded. Because
        # metadata established the complete grid and the returned A1 range
        # below must independently match it, each omitted bound is equivalent
        # to the requested whole-grid boundary. Never infer a missing sheet ID.
        if (not isinstance(grid, dict) or not set(grid) <= {"sheetId", *bounds}
                or type(grid.get("sheetId")) is not int or grid["sheetId"] != sheet_id
                or any(key in grid and (type(grid[key]) is not int or grid[key] != bound)
                       for key, bound in bounds.items())):
            _content_held(trace, "GRID")
        values = match.get("valueRange")
        quoted = "'" + title.replace("'", "''") + "'"
        full_ranges = {v + "!A1:Z1000" for v in (title, quoted)}
        if (not isinstance(values, dict) or not isinstance(values.get("range"), str)
                or values["range"] not in full_ranges or values.get("majorDimension") != "ROWS"):
            _content_held(trace, "RANGE")
        # Exact canonical row only. Formula-returned empties, extra cells,
        # unverified/omitted/null values and any later rows all hold.
        if values.get("values") != [list(DELIVERY_FIELDS)]:
            _content_held(trace, "HEADER")
        if trace is not None:
            trace.mark("SHEET_RECHECK")
        metadata()

    def sheet_metadata(self, spreadsheet):
        if spreadsheet != self.spreadsheet:
            raise ValueError("worksheet scope mismatch")
        return [{"sheet_id": self.sheet_id, "title": self.title}]

    def read_rows(self, spreadsheet, title):
        if (spreadsheet, title) != (self.spreadsheet, self.title):
            raise ValueError("worksheet scope mismatch")
        return [list(DELIVERY_FIELDS)]


class _SingleTransactionRepository:
    initialized_only = True

    def __init__(self, connection):
        self.connection = connection
        self.used = False

    @contextmanager
    def connect(self):
        if self.used:
            raise ValueError("registration requires exactly one shared writer transaction")
        self.used = True
        yield self.connection


def _validate_manual_request(value):
    request = value["request"]
    digest = provisioning_payload_sha256(request)
    normalized = PausedClientRegistration.model_validate(request)
    payload = normalized.payload
    spreadsheet = spreadsheet_id_from_value(payload.sheet.url)
    excluded = value["excluded_workbook"]
    header = tuple(DELIVERY_FIELDS)
    header_sha = sha256(json.dumps(list(header), ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
    if (
        not isinstance(excluded, str) or spreadsheet_id_from_value(excluded) != excluded
        or excluded == spreadsheet or payload.daily_limit != 1 or payload.delivery_mode != "review"
        or payload.criteria.work_modes != ["remote"] or payload.criteria.freshness_hours != 72
        or payload.sheet.column_mapping != {field: field for field in header}
        or normalized.header_sha256 != header_sha
    ):
        raise ValueError("manual registration request is not the exact new paused test subject")
    return request, digest, normalized, spreadsheet


def _prepared_destination(observed, value, spreadsheet):
    payload = value.payload
    client_id = _client_id(payload.client_name, value.request_id)
    header = tuple(DELIVERY_FIELDS)
    if (observed.sheet_metadata(spreadsheet) != [{"sheet_id": value.sheet_id, "title": payload.sheet.tab}]
            or observed.read_rows(spreadsheet, payload.sheet.tab) != [list(header)]):
        raise ValueError("prepared worksheet evidence changed")
    now = datetime.now(UTC)
    mapping = payload.sheet.column_mapping
    return ClientSheetDestination(
        client_id=client_id, destination_id="jobs", display_name=f"{payload.client_name} Jobs",
        spreadsheet_id=spreadsheet, sheet_id=value.sheet_id, tab_name=payload.sheet.tab,
        header=header, header_sha256=value.header_sha256, column_mapping=mapping,
        config_sha256=destination_config_sha(
            client_id=client_id, destination_id="jobs", spreadsheet_id=spreadsheet,
            sheet_id=value.sheet_id, tab_name=payload.sheet.tab, header=header, column_mapping=mapping,
        ),
        status="ready", created_at=now, updated_at=now,
    )


def _project_locked_receipt(connection, *, value, digest, prepared, result, env):
    """One exact row within the writer lock; no full catalogue or history scan."""
    rows = connection.execute(
        "SELECT r.operation,r.state,r.request_sha256,r.payload_json,r.result_json,"
        "o.display_name,o.destination_name,o.sourcing_plan_id,o.brief_sha256,o.brief_revision,"
        "p.status AS profile_status,p.delivery_mode,p.daily_quota,p.timezone,"
        "p.sourcing_plan_id AS profile_plan,d.status AS sheet_status,d.spreadsheet_id,d.sheet_id,"
        "d.tab_name,d.header_sha256,d.config_sha256 "
        "FROM operator_provisioning_requests r JOIN operator_clients o ON o.client_id=? AND o.destination_id=? "
        "JOIN client_delivery_profiles p ON p.client_id=o.client_id AND p.destination_id=o.destination_id "
        "JOIN client_sheet_destinations d ON d.client_id=p.client_id AND d.destination_id=p.destination_id "
        "WHERE r.request_id=? LIMIT 2",
        (prepared.client_id, prepared.destination_id, value.request_id),
    ).fetchall()
    expected_result = {
        "client_name": value.payload.client_name, "destination_name": prepared.display_name,
        "profile_id": delivery_profile_control_id(prepared.client_id, prepared.destination_id),
        "delivery_mode": "review", "daily_limit": 1, "sheet_status": "ready",
        "brief_revision": 1, "profile_status": "paused",
    }
    plan_id = f"operator-{prepared.client_id}"
    if len(rows) != 1 or result != expected_result:
        raise ValueError("registration receipt projection unconfirmed")
    row = rows[0]
    expected = {
        "operation": "create_client", "state": "completed", "request_sha256": digest,
        "payload_json": "{}", "display_name": value.payload.client_name,
        "destination_name": prepared.display_name, "sourcing_plan_id": plan_id,
        "brief_sha256": brief_sha256(_search_brief(prepared.client_id, value.payload.criteria)),
        "brief_revision": 1, "profile_status": "paused", "delivery_mode": "review",
        "daily_quota": 1, "timezone": value.payload.timezone, "profile_plan": plan_id,
        "sheet_status": "ready", "spreadsheet_id": prepared.spreadsheet_id,
        "sheet_id": prepared.sheet_id, "tab_name": prepared.tab_name,
        "header_sha256": prepared.header_sha256, "config_sha256": prepared.config_sha256,
    }
    if any(row[key] != val for key, val in expected.items()) or json.loads(row["result_json"]) != expected_result:
        raise ValueError("registration receipt projection unconfirmed")
    # All private fields stay in the existing provision-result AEAD envelope.
    # This is a targeted result, NEVER JOBSIFT_OPERATOR_STATE or global control readiness.
    return {
        "schema_version": "paused-registration-receipt-v1",
        "operation": "register_paused_client", "request_id": value.request_id,
        "request_sha256": digest, "run_id": env["GITHUB_RUN_ID"], "run_attempt": 1,
        "head_sha": env["GITHUB_SHA"], "catalogue_complete": False, "controls_available": False,
        "result": {**expected_result, "spreadsheet_id": prepared.spreadsheet_id,
                   "sheet_id": prepared.sheet_id, "tab_name": prepared.tab_name,
                   "header_sha256": prepared.header_sha256},
    }


def _validated_database_target(env, *, expected_host, expected_database, expected_role, trace):
    """Build explicit libpq parameters from a pinned target and scoped credential.

    Neither the source URI nor its database path reaches libpq. The one known
    sibling path is allowed only as a credential container for the SAME exact
    independently pinned role on the same direct host. Never read a legacy DSN.
    The exact failure category is public-safe, not a raw parser/driver error.
    """
    def held(reason):
        trace.mark("DATABASE_TARGET_" + reason)
        raise ValueError("database target held") from None

    trace.mark("DATABASE_TARGET")
    # The exact protected payload digest pins these independently verified
    # control-plane names. No arbitrary new database, role or sibling allowed.
    if expected_database != "neondb" or expected_role != "neondb_owner":
        held("PIN")
    # Retain the original fail-closed ambient libpq check. Do not clear or
    # reinterpret process settings and accidentally allow a hidden fallback.
    if any(name.startswith("PG") for name in env) or any(name.startswith("PG") for name in os.environ):
        held("AMBIENT_PG")
    if not Path(SYSTEM_CA).is_file() or not os.access(SYSTEM_CA, os.R_OK):
        held("CA")
    dsn = env.get("JOBSIFT_MANUAL_REGISTER_DIRECT_DSN")
    if dsn is None or dsn == "":
        held("DSN_MISSING")
    if (type(dsn) is not str or len(dsn) > 4096 or any(not 33 <= ord(char) <= 126 for char in dsn)
            or re.search(r"%(?![0-9A-Fa-f]{2})", dsn)):
        held("DSN_MALFORMED")
    try:
        url = urlsplit(dsn)
    except ValueError:
        held("DSN_MALFORMED")
    if url.scheme not in {"postgresql", "postgres"}:
        held("SCHEME")
    if "#" in dsn:
        held("FRAGMENT")
    if url.path not in {"/" + expected_database, "/jobsift"}:
        held("PATH")
    if (type(expected_host) is not str or len(expected_host) > 253
            or not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+", expected_host)
            or url.hostname != expected_host):
        held("HOST")
    try:
        port = url.port
    except ValueError:
        held("PORT")
    if port not in {None, 5432}:
        held("PORT")
    if url.netloc.count("@") != 1 or not url.username or not url.password:
        held("AUTH")
    # libpq will percent-decode URI userinfo. Reject empty, invalid UTF-8
    # or control-bearing credentials without ever logging them.
    try:
        username, password = (unquote(item, errors="strict") for item in (url.username, url.password))
    except UnicodeError:
        held("AUTH")
    if any(not item.strip() or any(ord(char) < 32 or ord(char) == 127 for char in item)
           for item in (username, password)):
        held("AUTH")
    if username != expected_role:
        held("ROLE")
    if url.netloc.rsplit("@", 1)[1] not in {expected_host, expected_host + ":5432"}:
        held("PORT")
    try:
        params = parse_qs(url.query, strict_parsing=True, keep_blank_values=True, errors="strict")
    except (ValueError, UnicodeError):
        held("DSN_MALFORMED")
    if not set(params) <= {"sslmode", "channel_binding"}:
        held("OPTION_KEYS")
    if any(len(values) != 1 for values in params.values()):
        held("OPTION_DUPLICATES")
    if any(values[0] == "" for values in params.values()):
        held("OPTION_BLANK")
    if (params.get("sslmode", ["verify-full"])[0] not in {"require", "verify-ca", "verify-full"}
            or params.get("channel_binding", ["prefer"])[0] not in {"prefer", "require"}):
        held("OPTION_VALUES")
    # Never pass the original URI to the driver: explicit host, database,
    # role, password and verified TLS are the entire credential/target binding.
    # The caller never logs this private mapping, even on connection failure.
    return {
        "host": expected_host,
        "port": 5432,
        "dbname": expected_database,
        "user": expected_role,
        "password": password,
        "sslmode": "verify-full",
        "sslrootcert": SYSTEM_CA,
        "channel_binding": params.get("channel_binding", ["prefer"])[0],
    }


def run_once(env, *, trace=None):
    trace = RegistrationTrace() if trace is None else trace
    trace.mark("RUN_SCOPE")
    check_scope(env)
    trace.mark("PRIVATE_PIN")
    value = private_envelope(env)
    trace.mark("PRIVATE_REQUEST")
    request, digest, normalized, spreadsheet = _validate_manual_request(value)
    # Validate the existing private receipt transport before any external call.
    # A synthetic ciphertext is discarded; never emit it or a secret value.
    _encrypt_result({"schema_version": "paused-registration-receipt-v1"})
    # Validate secrets and identity before constructing any transport.
    trace.mark("WORKER_TARGET")
    config = json.loads(env["GOOGLE_SERVICE_ACCOUNT_JSON"])
    if config.get("type") != "service_account" or config.get("client_email") != value["service_account_email"] or config.get("token_uri") != TOKEN_URI:
        raise ValueError("worker identity held")
    database_target = _validated_database_target(
        env, expected_host=value["database_host"], expected_database=value["database_name"],
        expected_role=value["database_role"], trace=trace,
    )
    trace.mark("RUNTIME_IMPORT")
    from google.oauth2.service_account import Credentials
    import psycopg
    from psycopg.rows import dict_row
    from job_scout.storage.postgres import PostgresConnection

    trace.mark("TOKEN")
    credentials = Credentials.from_service_account_info(config, scopes=[
        "https://www.googleapis.com/auth/spreadsheets.readonly",
    ])
    with _isolated_http_session() as token_session:
        transport = SingleTokenRequest(token_session)
        credentials.refresh(transport)
        token = credentials.token
        if not transport.attempted or not isinstance(token, str) or not re.fullmatch(r"[!-~]{1,8192}", token):
            raise ValueError("service-account token not established")
    # Plain fixed bearer session: no AuthorizedSession, auto-refresh or
    # second token request. Read-only scope and exact three endpoint calls.
    with _isolated_http_session() as session:
        session.headers["Authorization"] = "Bearer " + token
        try:
            observed = PreparedSheet(session, spreadsheet, normalized.sheet_id, normalized.payload.sheet.tab, trace=trace)
        finally:
            session.headers.pop("Authorization", None)
    prepared = _prepared_destination(observed, normalized, spreadsheet)
    # Explicit one-shot exception, no reusable raw fallback or guard flag.
    # The owner must independently authorize this exact temporary protected
    # run; SQL deadlines/results are NOT a billed-wire-byte guarantee.
    trace.mark("DATABASE_CONNECT")
    with psycopg.connect(row_factory=dict_row, autocommit=False, connect_timeout=5, **database_target) as raw:
        trace.mark("DATABASE_PREFLIGHT")
        raw.execute("SET LOCAL search_path=public,pg_catalog")
        raw.execute("SET LOCAL statement_timeout='2s'")
        raw.execute("SET LOCAL lock_timeout='1s'")
        raw.execute("SET LOCAL idle_in_transaction_session_timeout='5s'")
        # Unsupported transaction_timeout also holds rather than silently loosening.
        raw.execute("SET LOCAL transaction_timeout='10s'")
        schema = raw.execute("SELECT schema_version FROM jobsift_schema_metadata WHERE singleton=TRUE").fetchone()
        if schema != {"schema_version": "postgres-v1"}:
            raise ValueError("database schema held")
        trace.mark("REGISTRATION_TRANSACTION")
        connection = PostgresConnection(raw)
        receipt = register_prepared_paused_client(
            _SingleTransactionRepository(connection), private_request=request,
            expected_request_sha256=digest, prepared=prepared,
        )
        trace.mark("RECEIPT_PROJECTION")
        projection = _project_locked_receipt(
            connection, value=normalized, digest=digest, prepared=prepared, result=receipt, env=env,
        )
        ciphertext = _encrypt_result(projection)
        trace.mark("COMMIT_UNCONFIRMED")
    # The encrypted receipt is emitted only after the context confirms commit.
    return ciphertext


def main():
    trace = RegistrationTrace()
    try:
        result = run_once(os.environ, trace=trace)
    except Exception:  # fixed public result, never print raw exceptions or private metadata
        # Only the allowlisted boundary, never raw provider/validation errors.
        print("MANUAL_REGISTRATION_STAGE=" + trace.stage)
        print("MANUAL_REGISTRATION=HELD_OR_UNCONFIRMED_NO_RETRY")
        raise SystemExit(1) from None
    print("JOBSIFT_PAUSED_REGISTRATION_RECEIPT_CIPHERTEXT=" + result)
    print("MANUAL_REGISTRATION=REGISTERED_PAUSED_REVIEW_ONLY")


if __name__ == "__main__":
    main()
