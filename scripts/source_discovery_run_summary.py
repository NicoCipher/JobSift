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
    if type(health.get("deferred_due_to_runtime")) is int and health["deferred_due_to_runtime"] > 0:
        lines.append(f"- Health pass incomplete: {health['deferred_due_to_runtime']} unchecked boards remain due after the runtime budget.")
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
    hcl = report.get("headcountlabs")
    if isinstance(hcl, dict) and hcl.get("status") != "disabled":
        hcl_status = hcl.get("status")
        if not isinstance(hcl_status, str) or hcl_status not in {"success", "partial", "failed", "skipped", "stopped", "cooldown"}:
            hcl_status = "unknown"
        lines.extend([
            "",
            f"### Headcount Labs discovery: {hcl_status}",
            f"- Records consumed: {counter(hcl, 'records_consumed')}",
            f"- Monthly records used: {counter(hcl, 'monthly_records_used')} / {counter(hcl, 'monthly_record_cap')}",
            f"- Raw leads: {counter(hcl, 'raw_leads')}",
            f"- Canonical ATS leads: {counter(hcl, 'canonical_ats_leads')}",
            f"- Single-posting verifiable leads: {counter(hcl, 'single_posting_verifiable')}",
            f"- Newly queued boards (secondary fallback, not verified jobs): {counter(hcl, 'new_targets')}",
            (f"- Verified eligible jobs persisted to shared inventory: {counter(hcl, 'persisted_jobs')}"
             if hcl.get("job_level_routing") is True else "- Verified jobs (discovery-only pass): 0"),
            f"- Individual employer requests: {counter(hcl, 'employer_requests_sent')}",
            f"- Duplicates suppressed: {counter(hcl, 'duplicates_suppressed')}",
            "- Attribution: Data discovered via Headcount Labs (ODbL 1.0). Official ATS verification still applies.",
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
    if payload is None:
        try:
            progress = json.loads(args.report.with_suffix(".progress.json").read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError):
            return
        stages = {"initializing", "common_crawl", "headcountlabs", "selecting_health", "health",
                  "finalizing_health", "post_admission_verification", "complete",
                  "cc_collection", "cc_cursor_read", "cc_page_count", "cc_page_fetch",
                  "cc_observe", "cc_cursor_commit"}
        if isinstance(progress, dict) and isinstance(progress.get("stage"), str) and progress["stage"] in stages:
            print(f"Last recorded phase: {progress['stage']}.")
            for key in ("elapsed_seconds", "completed_queries", "selected", "committed", "deferred_due_to_runtime"):
                value = progress.get(key)
                if type(value) is int and value >= 0:
                    print(f"- {key}: {value}")


if __name__ == "__main__":
    main()
