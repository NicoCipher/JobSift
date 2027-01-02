from scripts.source_discovery_run_summary import discovery_summary


def report(status, **discovery):
    return {
        "discovery_version": "live-source-discovery-v1",
        "discovery": {"status": status, **discovery},
        "health": {"checked": 300, "newly_admitted": 0},
    }


def test_upstream_outage_never_looks_like_success_or_a_new_delivery():
    summary = discovery_summary(
        report("partial", queries_failed=2, queries_skipped=7, error="raw private details")
    )
    assert "New-source search was incomplete" in summary
    assert "Failed search queries: 2" in summary
    assert "Skipped search queries: 7" in summary
    assert "Boards checked for health: 300" in summary
    assert "Newly admitted boards: 0" in summary
    assert "sheet delivery are separate" in summary
    assert "raw private details" not in summary


def test_success_can_legitimately_have_no_admissions():
    summary = discovery_summary(report("success"))
    assert "New-source search completed" in summary
    assert "Newly admitted boards: 0" in summary


def test_missing_and_malformed_report_do_not_invent_zero_admissions():
    assert "admissions are unknown" in discovery_summary(None)
    assert "admissions are unknown" in discovery_summary(report(["success"]))
    data = report("failed")
    data["health"] = {"checked": True, "newly_admitted": -1}
    summary = discovery_summary(data)
    assert "health: unknown" in summary
    assert "admitted boards: unknown" in summary


def test_reviewed_pilot_summary_keeps_queue_admission_and_delivery_separate():
    data = report("skipped")
    data["reviewed_seed"] = {
        "reviewed_coordinates": 5,
        "queued_candidates": 4,
        "case_alias_held": 1,
        "probe_classifications": {},
        "not_probed_identities": ["a", "b", "c", "d", "e"],
        "newly_admitted_identities": [],
        "active_in_final_overlay": ["b"],
    }
    summary = discovery_summary(data)
    assert "Common Crawl was skipped. One standard health pass can recheck existing boards." in summary
    assert "Expected boards: 5" in summary
    assert "Newly queued (not admitted): 4" in summary
    assert "Case aliases held: 1" in summary
    assert "Actually probed: 0" in summary
    assert "Not probed this pass: 5" in summary
    assert "Newly admitted this pass: 0" in summary
    assert "Active in final overlay: 1" in summary
    assert "No job was verified or delivered" in summary
    assert "Reviewed Greenhouse pilot" not in discovery_summary(report("success"))

def test_headcount_status_does_not_publish_arbitrary_report_strings():
    data = report("success")
    data["headcountlabs"] = {"status": "SYNTHETIC_PRIVATE_TARGET_CANARY"}
    summary = discovery_summary(data)
    assert "Headcount Labs discovery: unknown" in summary
    assert "SYNTHETIC_PRIVATE_TARGET_CANARY" not in summary
    for status in ("success", "partial", "failed", "skipped", "stopped", "cooldown"):
        data["headcountlabs"]["status"] = status
        assert f"Headcount Labs discovery: {status}" in discovery_summary(data)
    data["headcountlabs"]["status"] = "disabled"
    assert "Headcount Labs discovery:" not in discovery_summary(data)


def test_incomplete_health_pass_is_reported_separately_from_discovery():
    data = report("success")
    data["health"].update(checked=100, deferred_due_to_runtime=200)
    summary = discovery_summary(data)
    assert "Health pass incomplete: 200 unchecked boards remain due" in summary
    assert "Boards checked for health: 100" in summary


def test_missing_final_report_uses_safe_aggregate_progress(tmp_path, monkeypatch, capsys):
    import json
    import sys

    from scripts.source_discovery_run_summary import main

    output = tmp_path / "report.json"
    output.with_suffix(".progress.json").write_text(json.dumps({
        "stage": "health", "elapsed_seconds": 1234, "selected": 300, "committed": 100,
        "private": "PRIVATE_PROVIDER_COORDINATE",
    }))
    monkeypatch.setattr(sys, "argv", ["summary", str(output)])
    main()
    result = capsys.readouterr().out
    assert "New admissions are unknown" in result
    assert "Last recorded phase: health" in result
    assert "committed: 100" in result
    assert "PRIVATE_PROVIDER_COORDINATE" not in result


def test_missing_report_records_bounded_common_crawl_subphase(tmp_path, monkeypatch, capsys):
    import json
    import sys

    from scripts.source_discovery_run_summary import main

    output = tmp_path / "report.json"
    output.with_suffix(".progress.json").write_text(json.dumps({
        "stage": "cc_observe", "elapsed_seconds": 220, "completed_queries": 2,
        "unsafe_provider_url": "PRIVATE_CANARY",
    }))
    monkeypatch.setattr(sys, "argv", ["summary", str(output)])
    main()
    result = capsys.readouterr().out
    assert "New admissions are unknown" in result
    assert "Last recorded phase: cc_observe" in result
    assert "completed_queries: 2" in result
    assert "PRIVATE_CANARY" not in result
