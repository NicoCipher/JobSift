"""Temporary protected manual registration runner; NEVER a production launcher.

The separate owner-approved manual exception is deliberately not a shared
transfer-budget issuer. One independently pinned protected attempt only.
"""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

from job_scout.delivery_destinations import DELIVERY_FIELDS
from job_scout.manual_test_registration import register_paused_test_client, validate_private_registration
from job_scout.operator_clients import provisioning_payload_sha256

REPO = "NicoCipher/JobSift"
REF = "refs/heads/diagnostic/manual-sheet-register-once-dec26"
WORKFLOW = ".github/workflows/operator-client-provision.yml"
OWNER_ID = "155632225"
REPO_ID = "1356268330"
MAX_BODY = 128 * 1024
TOKEN_MAX_BODY = 32 * 1024
TOKEN_URI = "https://oauth2.googleapis.com/token"
SYSTEM_CA = "/etc/ssl/certs/ca-certificates.crt"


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
        or set(value) != {"request", "service_account_email", "database_host"}
        or json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False) != raw
        or provisioning_payload_sha256(value) != env["JOBSIFT_MANUAL_REGISTER_PIN_DIGEST"]
    ):
        raise ValueError("private registration pin mismatch")
    return value


def _bounded_bytes(response, cap):
    if (response.status_code != 200
            or response.headers.get("Content-Encoding", "identity") != "identity"):
        raise ValueError("private transport held")
    content = bytearray()
    for chunk in response.iter_content(chunk_size=4096):
        if len(content) + len(chunk) > cap:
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


def _bounded_json(session, method, url, **kwargs):
    with session.request(method, url, timeout=(5, 5), stream=True, allow_redirects=False,
                         headers={"Accept-Encoding": "identity"}, **kwargs) as response:
        value = json.loads(_bounded_bytes(response, MAX_BODY))
        if not isinstance(value, dict):
            raise ValueError("worksheet response invalid")
        return value


class PreparedSheet:
    """Immutable, exact full-grid response; no network or mutation after preflight."""
    def __init__(self, session, spreadsheet, sheet_id, title):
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

        metadata()
        filt = {"gridRange": {"sheetId": sheet_id}}
        data = _bounded_json(session, "POST", url + "/values:batchGetByDataFilter", json={
            "dataFilters": [filt], "majorDimension": "ROWS", "valueRenderOption": "FORMULA",
        })
        if data.get("spreadsheetId") != spreadsheet or not isinstance(data.get("valueRanges"), list) or len(data["valueRanges"]) != 1:
            raise ValueError("worksheet content unconfirmed")
        match = data["valueRanges"][0]
        if (not isinstance(match, dict) or match.get("dataFilters") != [filt]
                or type(match["dataFilters"][0]["gridRange"]["sheetId"]) is not int):
            raise ValueError("worksheet content scope mismatch")
        values = match["valueRange"]
        quoted = "'" + title.replace("'", "''") + "'"
        full_ranges = {v + suffix for v in (title, quoted) for suffix in (
            "", "!A1:Z1000", "!A:Z", "!A1:Z", "!1:1000",
        )}
        if values.get("range") not in full_ranges or values.get("majorDimension") != "ROWS":
            raise ValueError("worksheet content scope mismatch")
        # Exact canonical row only. Formula-returned empties, extra cells,
        # unverified/omitted/null values and any later rows all hold.
        if values.get("values") != [list(DELIVERY_FIELDS)]:
            raise ValueError("test worksheet is not canonical header-only")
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

    @contextmanager
    def connect(self):
        yield self.connection


def run_once(env):
    check_scope(env)
    value = private_envelope(env)
    request = value["request"]
    digest = provisioning_payload_sha256(request)
    _, normalized, spreadsheet, sheet_id = validate_private_registration(request, digest)
    if any(key not in DELIVERY_FIELDS or target != key
           for key, target in normalized.sheet.column_mapping.items()):
        raise ValueError("canonical test header mapping required")
    # Validate secrets and identity before constructing any transport.
    config = json.loads(env["GOOGLE_SERVICE_ACCOUNT_JSON"])
    if config.get("type") != "service_account" or config.get("client_email") != value["service_account_email"] or config.get("token_uri") != TOKEN_URI:
        raise ValueError("worker identity held")
    # Do not let libpq resolve a different service, host, hostaddr, passfile,
    # options or ambient SSL setting. No process-level fallback.
    if any(name.startswith("PG") for name in env) or any(name.startswith("PG") for name in os.environ):
        raise ValueError("database ambient configuration held")
    if not Path(SYSTEM_CA).is_file() or not os.access(SYSTEM_CA, os.R_OK):
        raise ValueError("trusted system CA unavailable")
    dsn = env["NEON_DATABASE_URL"]
    url = urlsplit(dsn)
    params = parse_qs(url.query, strict_parsing=True)
    if (url.scheme not in {"postgresql", "postgres"} or url.hostname != value["database_host"]
            or url.path != "/neondb" or url.port not in {None, 5432} or url.fragment
            or not set(params) <= {"sslmode", "channel_binding"}
            or any(len(values) != 1 for values in params.values())):
        raise ValueError("database target held")
    from google.oauth2.service_account import Credentials
    import psycopg
    from psycopg.rows import dict_row
    from job_scout.storage.postgres import PostgresConnection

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
            prepared = PreparedSheet(session, spreadsheet, sheet_id, normalized.sheet.tab)
        finally:
            session.headers.pop("Authorization", None)
    # Explicit one-shot exception, no reusable raw fallback or guard flag.
    # The owner must independently authorize this exact temporary protected
    # run; SQL deadlines/results are NOT a billed-wire-byte guarantee.
    with psycopg.connect(dsn, row_factory=dict_row, autocommit=False, connect_timeout=5,
                         sslmode="verify-full", sslrootcert=SYSTEM_CA, host=url.hostname,
                         port=5432, dbname="neondb") as raw:
        raw.execute("SET LOCAL search_path=public,pg_catalog")
        raw.execute("SET LOCAL statement_timeout='2s'")
        raw.execute("SET LOCAL lock_timeout='1s'")
        raw.execute("SET LOCAL idle_in_transaction_session_timeout='5s'")
        # Unsupported transaction_timeout also holds rather than silently loosening.
        raw.execute("SET LOCAL transaction_timeout='10s'")
        schema = raw.execute("SELECT schema_version FROM jobsift_schema_metadata WHERE singleton=TRUE").fetchone()
        if schema != {"schema_version": "postgres-v1"}:
            raise ValueError("database schema held")
        register_paused_test_client(
            _SingleTransactionRepository(PostgresConnection(raw)), private_request=request,
            expected_request_sha256=digest, gateway=prepared,
        )
    # A commit exception or unknown acknowledgement is never success.
    return "REGISTERED_PAUSED_REVIEW_ONLY"


def main():
    try:
        result = run_once(os.environ)
    except Exception:  # fixed public result, never print raw exceptions or private metadata
        print("MANUAL_REGISTRATION=HELD_OR_UNCONFIRMED_NO_RETRY")
        raise SystemExit(1) from None
    print("MANUAL_REGISTRATION=" + result)


if __name__ == "__main__":
    main()
