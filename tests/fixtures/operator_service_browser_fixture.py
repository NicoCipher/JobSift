"""Disposable browser-to-real-service fixture. Never use a real catalogue or DB.

With the existing repository dev/service dependencies and frontend Chrome installed,
run only in a disposable shell with all production credentials unset. From repo root:

    fixture=$(mktemp -d)/catalogue
    PYTHONPATH=. python3 tests/fixtures/operator_service_browser_fixture.py "$fixture" 8009
    export JOBSIFT_SERVICE_CONFIG="$fixture/operator.service.local.json"
    export JOBSIFT_SERVICE_TEST_DB="$fixture/domain.sqlite"
    export JOBSIFT_SERVICE_TEST_LOG="$fixture/service.log"
    export JOBSIFT_SERVICE_URL=http://127.0.0.1:8009 JOBSIFT_TEST_REAL_SERVICE=1
    export NEXT_PUBLIC_JOBSIFT_LIVE=1 NEXT_PUBLIC_JOBSIFT_OPERATOR=0 NEXT_TELEMETRY_DISABLED=1
    export JOBSIFT_REQUIRE_OWNER_AUTH=1
    export JOBSIFT_OWNER_TEST_KEY=$(node -e 'process.stdout.write(require("crypto").randomBytes(32).toString("base64url"))')
    export JOBSIFT_OWNER_SESSION_SECRET=$(node -e 'process.stdout.write(require("crypto").randomBytes(32).toString("base64url"))')
    export JOBSIFT_OWNER_ACCESS_KEY_SHA256=$(node -e 'process.stdout.write(require("crypto").createHash("sha256").update(process.env.JOBSIFT_OWNER_TEST_KEY).digest("hex"))')
    cd frontend && npx playwright test --config=playwright.operator-service.config.ts

For the explicitly unauthenticated localhost development control, repeat with
JOBSIFT_REQUIRE_OWNER_AUTH=0. Do not print generated fixture keys; discard the
temporary fixture and its synthetic-only access log after the run.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

from job_scout.domain.models import Job, JobMatch, SearchBrief
from job_scout.history import HistoricalRecord
from job_scout.storage.sqlite import SQLiteRepository

CLIENT = "fixture-browser-client"
HIDDEN = "fixture-hidden-client"


def build(root: Path, port: int) -> None:
    if (any(os.getenv(k) for k in ("NEON_DATABASE_URL", "TURSO_DATABASE_URL", "DATABASE_URL", "TURSO_AUTH_TOKEN"))
            or os.getenv("JOBSIFT_PERSISTENCE_BACKEND", "sqlite") not in ("", "sqlite")):
        raise ValueError("Browser fixture refuses remote database configuration")
    # Caller must supply a newly made disposable directory. Never replace data.
    root.mkdir(mode=0o700, exist_ok=False)
    db = root / "domain.sqlite"
    repo = SQLiteRepository(db)
    now = datetime.now(UTC)
    jobs = []
    for n in range(1, 44):
        hidden = n == 43
        url = f"https://fixture.invalid/roles/{n:03d}"
        jobs.append(Job(id=f"fixture-posting-{n:03d}", source="greenhouse",
            source_job_id=str(n), source_board_id="fixture-board",
            title="Hidden role marker" if hidden else f"Service Fixture Engineer {n:03d}",
            company="Hidden employer marker" if hidden else "Disposable Example Employer",
            description_text=f"Registered service synthetic role {n:03d}",
            job_url=url, canonical_url=url, content_fingerprint=f"fixture-{n}",
            discovered_at=now - timedelta(seconds=n), last_seen_at=now,
            posted_at=now - timedelta(hours=1), remote_status="remote", country="United States"))
    repo.upsert_jobs(jobs)
    for n, job in enumerate(jobs, 1):
        repo.save_match(JobMatch(job_id=job.id, client_id=HIDDEN if n == 43 else CLIENT,
            decision="strong_match" if n % 2 else "possible_match", matcher_version="browser-fixture",
            matched_reasons=["Disposable registered match evidence"], evaluated_at=now))
    destination = str(root / "never-written.csv")
    repo.mark_exported(jobs[0].id, CLIENT, destination)
    record = HistoricalRecord("https://fixture.invalid/history/1", "https://fixture.invalid/history/1",
                              None, None, None, "Registered history marker", "Disposable Example Employer",
                              "unknown", "Fixture only", 2)
    repo.import_historical_records(client_id=CLIENT, workbook_sha256="b" * 64, records=[record])
    with repo.connect() as c:
        history_id = c.execute("SELECT id FROM historical_job_links WHERE client_id=?", (CLIENT,)).fetchone()[0]
    brief = root / "brief.json"
    brief.write_text(SearchBrief(client_id=CLIENT, target_roles=["Software Engineer"]).model_dump_json())
    config = {
        "mode": "development", "trusted_development": True,
        "bind_host": "127.0.0.1", "origin": f"http://127.0.0.1:{port}",
        "operator_id": "fixture-operator", "operator_display_name": "Disposable Operator Marker",
        "allowed_client_ids": [CLIENT], "database_path": db.name,
        "clients": [{"client_id": CLIENT, "display_name": "Disposable Client Marker"},
                    {"client_id": HIDDEN, "display_name": "Hidden Client Marker"}],
        "destinations": [{"client_id": CLIENT, "destination_id": "fixture-destination",
                          "display_name": "Disposable Destination", "domain_key": destination}],
        "briefs": [{"brief_id": "fixture-brief", "brief_revision_id": "fixture-revision",
                    "client_id": CLIENT, "revision_label": "Fixture V1", "artifact_path": brief.name,
                    "content_sha256": hashlib.sha256(brief.read_bytes()).hexdigest(),
                    "registered_at": now.isoformat()}],
        "history": [{"history_entry_id": "fixture-history", "client_id": CLIENT, "historical_row_id": history_id},
                    {"history_entry_id": "fixture-delivery", "client_id": CLIENT,
                     "posting_id": jobs[0].id, "destination_id": "fixture-destination"}],
    }
    (root / "operator.service.local.json").write_text(json.dumps(config))


if __name__ == "__main__":
    build(Path(sys.argv[1]), int(sys.argv[2]))
