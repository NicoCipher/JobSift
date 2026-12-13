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
