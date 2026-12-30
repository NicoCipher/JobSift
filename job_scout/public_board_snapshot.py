"""Scheduled public board discovery. A healthy board is not a delivery grant."""

import json
import os
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory

from job_scout.source_discovery import CommonCrawlDiscovery, run_once, utc_now
from job_scout.storage.factory import create_repository, selected_backend
from job_scout.storage.source_discovery import SourceDiscoveryStore


def snapshot(output: Path):
    if (
        selected_backend() != "sqlite"
        or os.getenv("JOBSIFT_NEON_TRANSFER_GUARD") != "true"
        or any(
            os.getenv(k)
            for k in (
                "NEON_DATABASE_URL",
                "HEADCOUNTLABS_API_KEY",
                "JOBSIFT_DELIVERY_DSN",
                "TURSO_DATABASE_URL",
            )
        )
    ):
        raise RuntimeError("Public discovery requires isolated local storage")
    output.mkdir(exist_ok=False)
    now = utc_now()
    with TemporaryDirectory() as directory:
        database = Path(directory) / "boards.sqlite"
        report = run_once(
            database=database,
            base_registry_path=Path("config/source_registries/production_active_v1.json"),
            output=output / "report.json",
            max_health_checks=300,
            admission_max_age_hours=48,
            enable_headcountlabs=False,
            now=now,
            discovery_factory=partial(
                CommonCrawlDiscovery, initial_pass=int(now.timestamp()) // 28800
            ),
        )
        if report["discovery"]["status"] != "success":
            raise RuntimeError("Incomplete public discovery. No board snapshot published.")
        store = SourceDiscoveryStore(create_repository(database, initialized_only=True))
        targets, evidence = store.admitted_snapshot(now=now, max_health_age_hours=48)
        (output / "boards.json").write_text(
            json.dumps(
                {
                    "observed_at": now.isoformat(),
                    "targets": [item.model_dump(mode="json") for item in targets],
                    "health": evidence,
                }
            ),
            encoding="utf-8",
        )


if __name__ == "__main__":
    snapshot(Path("source-discovery-result"))
