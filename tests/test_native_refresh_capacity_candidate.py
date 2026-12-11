from pathlib import Path


def test_native_refresh_uses_max_supported_scan_values_without_changing_backup():
    workflow = (
        Path(__file__).resolve().parents[1]
        / ".github/workflows/refresh-live-inventory.yml"
    ).read_text(encoding="utf-8")
    assert (
        "WORKDAY_TARGETS: "
        "${{ steps.trigger.outputs.mode == 'manual' && inputs.workday_targets || '25' }}"
    ) in workflow
    assert (
        "FAST_PROVIDER_COVERAGE_COHORTS: "
        "${{ steps.trigger.outputs.mode == 'manual' && inputs.fast_provider_coverage_cohorts || '6' }}"
    ) in workflow
    assert (
        "YIELD_EXTRA_BUDGET: "
        "${{ steps.trigger.outputs.mode == 'manual' && inputs.yield_extra_budget || '100' }}"
    ) in workflow
    assert (
        "WORKDAY_DETAIL_CONCURRENCY: ${{ steps.trigger.outputs.mode == 'manual' "
        "&& inputs.workday_detail_concurrency || (github.event_name == 'schedule' && '8' || '4') }}"
    ) in workflow
