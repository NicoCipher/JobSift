"""Isolated company-board discovery. Outputs evidence, never a production registry."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from tempfile import TemporaryDirectory

DEFAULT_REGISTRY = Path("config/source_registries/production_active_v1.json")
MAX_HEALTH_CHECKS = 12
MAX_REPORT_BYTES = 2_000_000
DISCOVERY_DEADLINE_SECONDS = 45
ENV_KEYS = frozenset({
    "PATH", "SYSTEMROOT", "TEMP", "TMP", "TMPDIR",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY",
    "http_proxy", "https_proxy", "no_proxy",
    "SSL_CERT_FILE", "SSL_CERT_DIR",
})


def discovery_environment(host: Mapping[str, str]) -> dict[str, str]:
    """Keep only network/runtime settings; never inherit JobSift provider credentials."""
    isolated = {key: val for key, val in host.items() if key in ENV_KEYS}
    isolated["JOBSIFT_PERSISTENCE_BACKEND"] = "sqlite"
    isolated["PYTHONNOUSERSITE"] = "1"
    return isolated


def run_isolated(
    *,
    registry: Path = DEFAULT_REGISTRY,
    max_health_checks: int = MAX_HEALTH_CHECKS,
    skip_discovery: bool = False,
    launch: Callable = subprocess.run,
) -> dict:
    if type(max_health_checks) is not int or not 1 <= max_health_checks <= MAX_HEALTH_CHECKS:
        raise ValueError(f"Health checks must be in 1..{MAX_HEALTH_CHECKS}.")
    if not registry.is_file():
        raise ValueError("A pinned local registry snapshot is required.")
    with TemporaryDirectory(prefix="jobsift-local-discovery-") as temp:
        scratch = Path(temp)
        output = scratch / "evidence.json"
        command = [
            sys.executable, "-m", "validation.no_neon_discovery.worker",
            "--database", str(scratch / "discovery.sqlite3"),
            "--base-registry", str(registry.resolve()),
            "--output", str(output),
            "--max-health-checks", str(max_health_checks),
            "--admission-max-age-hours", "48",
        ]
        if skip_discovery:
            command.append("--skip-discovery")
        try:
            launch(
                command, env=discovery_environment(os.environ), check=True,
                timeout=DISCOVERY_DEADLINE_SECONDS, stdout=subprocess.DEVNULL,
            )
        except subprocess.TimeoutExpired:
            return {
                "mode": "isolated_discovery", "production_admission": False, "links_published": 0,
                "report": {
                    "discovery": {"status": "timed_out", "reason": "discovery_deadline",
                                  "deadline_seconds": DISCOVERY_DEADLINE_SECONDS},
                    "health": {"checked": 0, "checked_known": False},
                },
            }
        if not output.is_file() or output.stat().st_size > MAX_REPORT_BYTES:
            raise ValueError("Discovery report missing or exceeds evidence size limit.")
        report = json.loads(output.read_text(encoding="utf-8"))
        if not isinstance(report, dict) or not isinstance(report.get("discovery"), dict):
            raise TypeError("Invalid discovery evidence.")
    return {
        "mode": "isolated_discovery",
        "production_admission": False,
        "links_published": 0,
        "report": report,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-registry", type=Path, default=DEFAULT_REGISTRY)
    parser.add_argument("--max-health-checks", type=int, default=MAX_HEALTH_CHECKS)
    parser.add_argument("--skip-discovery", action="store_true")
    args = parser.parse_args()
    try:
        report = run_isolated(
            registry=args.base_registry,
            max_health_checks=args.max_health_checks,
            skip_discovery=args.skip_discovery,
        )
    except (TypeError, ValueError, subprocess.SubprocessError) as error:
        parser.error(str(error))
    print(json.dumps(report, indent=2, sort_keys=True))
    if report["report"]["discovery"].get("status") in {"failed", "timed_out"}:
        raise SystemExit(1)


if __name__ == "__main__":
    main()

