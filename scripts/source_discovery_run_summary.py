"""Turn a saved discovery report into a bounded operator-facing CI summary."""
import argparse
import json
from pathlib import Path

_STATUSES = {"success", "partial", "failed", "skipped"}


def discovery_summary(report: object) -> str:
    if not isinstance(report, dict) or report.get("discovery_version") != "live-source-discovery-v1":
        return "Source discovery report unavailable. New admissions are unknown."
    discovery, health = report.get("discovery"), report.get("health")
    reviewed = report.get("reviewed_seed")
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
    elif status == "skipped" and isinstance(reviewed, dict):
        first = "Common Crawl was skipped. One standard health pass can recheck existing boards."
    elif status == "skipped":
        first = "New-source search was skipped. Only existing source health was considered."
    else:
        first = "New-source search completed."
    lines = [
        f"### Source discovery: {status}",
        first,
        "",
        f"- Failed search queries: {counter(discovery, 'queries_failed', '0' if status == 'success' else 'unknown')}",
        f"- Skipped search queries: {counter(discovery, 'queries_skipped', '0' if status == 'success' else 'unknown')}",
        f"- Boards checked for health: {counter(health, 'checked')}",
        f"- Newly admitted boards: {counter(health, 'newly_admitted')}",
        "- Inventory refresh and sheet delivery are separate outcomes.",
    ]
    job_first = discovery.get("job_first")
    if isinstance(job_first, dict):
        jf_status = str(job_first.get("status") or "unknown")
        enabled = job_first.get("enabled_sources")
        enabled_text = ", ".join(str(x) for x in enabled) if isinstance(enabled, list) and enabled else "none"
        lines.extend([
            "",
            f"### Job-first board discovery: {jf_status}",
            f"- Enabled sources: {enabled_text}",
            f"- New candidate targets queued: {counter(job_first, 'new_targets')}",
            "- Board dates are never treated as original posting publication proof.",
        ])
    if isinstance(reviewed, dict):
        def size(key: str, expected_type: type) -> str:
            value = reviewed.get(key)
            return str(len(value)) if type(value) is expected_type else "unknown"

        lines.extend([
            "",
            "### Reviewed Greenhouse pilot",
            f"- Expected boards: {counter(reviewed, 'reviewed_coordinates')}",
            f"- Newly queued (not admitted): {counter(reviewed, 'queued_candidates')}",
            f"- Case aliases held: {counter(reviewed, 'case_alias_held')}",
            f"- Actually probed: {size('probe_classifications', dict)}",
            f"- Not probed this pass: {size('not_probed_identities', list)}",
            f"- Newly admitted this pass: {size('newly_admitted_identities', list)}",
            f"- Active in final overlay: {size('active_in_final_overlay', list)}",
            "- See the run artifact for exact board identities. No job was verified or delivered by the pilot.",
        ])
    return "\n".join(lines)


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
