"""Turn a saved discovery report into a bounded operator-facing CI summary."""
import argparse
import json
from pathlib import Path

_STATUSES = {"success", "partial", "failed", "skipped"}


def discovery_summary(report: object) -> str:
    if not isinstance(report, dict) or report.get("discovery_version") != "live-source-discovery-v1":
        return "Source discovery report unavailable. New admissions are unknown."
    discovery, health = report.get("discovery"), report.get("health")
    if not isinstance(discovery, dict) or not isinstance(health, dict):
        return "Source discovery report unavailable. New admissions are unknown."
    status = discovery.get("status")
    if not isinstance(status, str) or status not in _STATUSES:
        return "Source discovery status is unknown. New admissions are unknown."

    def counter(container: dict, key: str, missing: str = "unknown") -> str:
        value = container.get(key)
        return str(value) if type(value) is int and value >= 0 else missing

    if status in {"partial", "failed"}:
        first = "New-source search was incomplete. A successful health check does not prove new source coverage."
    elif status == "skipped":
        first = "New-source search was skipped. Only existing source health was considered."
    else:
        first = "New-source search completed."
    return "\n".join([
        f"### Source discovery: {status}",
        first,
        "",
        f"- Failed search queries: {counter(discovery, 'queries_failed', '0' if status == 'success' else 'unknown')}",
        f"- Skipped search queries: {counter(discovery, 'queries_skipped', '0' if status == 'success' else 'unknown')}",
        f"- Boards checked for health: {counter(health, 'checked')}",
        f"- Newly admitted boards: {counter(health, 'newly_admitted')}",
        "- Inventory refresh and sheet delivery are separate outcomes.",
    ])


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("report", type=Path)
    args = parser.parse_args()
    try:
        payload = json.loads(args.report.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        payload = None
    print(discovery_summary(payload))


if __name__ == "__main__":
    main()
