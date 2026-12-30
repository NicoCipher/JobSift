import json
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest
from test_job34_paired_delivery import COLUMNS, Sheet, destination

from job_scout import cli
from job_scout.delivery_destinations import ClientSheetDestinationStore
from job_scout.delivery_profiles import ClientDeliveryProfileStore, delivery_profile_control_id
from job_scout.europe_profile_preflight import EUROPE_CLIENT_ID, validate
from job_scout.profile_delivery_runner import run_active_profiles
from job_scout.storage.sqlite import SQLiteRepository


def write(path, value):
    path.write_text(json.dumps(value), encoding="utf-8")
    return path


@pytest.fixture
def package(tmp_path):
    plan_dir = tmp_path / "plans"
    plan_dir.mkdir()
    brief = write(tmp_path / "brief.json", {
        "brief_version": "operator-style-sourcing-brief-v1",
        "client_id": EUROPE_CLIENT_ID, "target_roles": ["Software Engineer"],
        "target_market": {"countries": ["Poland", "Germany"], "intent": "must",
                          "unknown_policy": "reject"},
        "work_mode": {"modes": ["remote"], "intent": "must", "unknown_policy": "reject"},
        "posting_freshness": {"max_age_hours": 72, "unknown_policy": "reject"},
        "delivery_policy": {"max_jobs_per_employer_per_batch": 2},
    })
    plan = write(plan_dir / "europe.json", {
        "plan_id": EUROPE_CLIENT_ID, "search_brief": "../brief.json",
        "database": "unused-fixture.db", "csv": "unused-fixture.csv",
        "targets": [{"source": "greenhouse", "board": "fixture", "company": "Fixture"}],
    })
    registration = write(tmp_path / "registration.json", {
        "client_id": EUROPE_CLIENT_ID, "destination_id": "europe-fixture",
        "display_name": "Europe Fixture", "spreadsheet": "fake-europe", "tab": "Jobs",
        "column_mapping": COLUMNS,
    })
    return {
        "registration_file": registration, "plan_path": plan, "plan_dir": plan_dir,
        "daily_quota": 120, "status": "paused", "delivery_mode": "review",
        "timezone": "Africa/Lagos",
    }, brief


def test_existing_cli_binds_paused_fixed_identity_and_leaves_active_us_alone(
    tmp_path, package, monkeypatch,
):
    options, _ = package
    database = tmp_path / "profile-fixture.db"
    repo = SQLiteRepository(database)
    us_dest = destination(repo, "nicocipher", Sheet("us"))
    store = ClientDeliveryProfileStore(repo)
    us = store.upsert(
        client_id="nicocipher", destination_id=us_dest.destination_id, sourcing_plan_id="us",
        daily_quota=80, status="active", delivery_mode="auto", timezone="Africa/Lagos",
    )
    gateway = Sheet("europe")
    gateway.ensure_client_sheet = Mock(side_effect=AssertionError("writes forbidden"))
    monkeypatch.setattr(cli, "GoogleSheetsGateway", lambda: gateway)

    validate(**options)
    payload = ["--registration-file", str(options["registration_file"])]
    monkeypatch.setattr(sys, "argv", [
        "job-scout", "destination", "register-google-sheet-file", "--database", str(database),
        "--existing-only", *payload,
    ])
    cli.main()
    monkeypatch.setattr(sys, "argv", [
        "job-scout", "delivery-profile", "set-from-registration", "--database", str(database),
        *payload, "--plan", str(options["plan_path"]), "--daily-quota", "120",
        "--status", "paused", "--delivery-mode", "review", "--timezone", "Africa/Lagos",
    ])
    cli.main()
    current = store.get(EUROPE_CLIENT_ID, "europe-fixture")
    assert current.sourcing_plan_id == EUROPE_CLIENT_ID
    assert (current.status, current.delivery_mode, current.daily_quota) == ("paused", "review", 120)
    sheet = ClientSheetDestinationStore(repo).get(EUROPE_CLIENT_ID, "europe-fixture")
    assert sheet.logical_uri == "client-sheet://europe-fixture"
    assert sheet.spreadsheet_id == "fake-europe"
    assert store.get("nicocipher", us_dest.destination_id) == us
    gateway.ensure_client_sheet.assert_not_called()
    assert gateway.append_calls == 0

    factory = Mock(side_effect=AssertionError("paused profile contacted Sheets"))
    monkeypatch.setattr("job_scout.profile_delivery_runner.GoogleSheetsGateway", factory)
    result = run_active_profiles(
        database_path=database, plan_dir=options["plan_dir"], reports_dir=tmp_path / "reports",
        control_id=delivery_profile_control_id(EUROPE_CLIENT_ID, "europe-fixture"),
    )
    assert result[0]["action"] == "profile_paused"
    factory.assert_not_called()


@pytest.mark.parametrize("changes", [
    {"status": "active"}, {"delivery_mode": "auto"}, {"daily_quota": 2001},
    {"timezone": "Not/A-Time-Zone"},
])
def test_preflight_rejects_invalid_controls_before_database_or_gateway(package, changes):
    options, _ = package
    with pytest.raises((ValueError, KeyError)):
        validate(**(options | changes))


@pytest.mark.parametrize("field", ["registration_client", "brief_client", "target_scope", "plan_alias"])
def test_preflight_rejects_mismatched_binding_and_region_inference(package, field):
    options, brief = package
    if field == "registration_client":
        p = options["registration_file"]
        write(p, json.loads(p.read_text()) | {"client_id": "nicocipher"})
    elif field == "brief_client":
        write(brief, json.loads(brief.read_text()) | {"client_id": "nicocipher"})
    elif field == "target_scope":
        content = json.loads(brief.read_text())
        content["target_market"]["countries"] = ["EMEA"]
        write(brief, content)
    else:
        p = options["plan_path"]
        write(options["plan_dir"] / "duplicate.json", json.loads(p.read_text()))
    with pytest.raises(ValueError):
        validate(**options)


@pytest.mark.parametrize("countries", [
    ["United Kingdom"], ["GB"], ["UK"], ["Germany", "Poland"], ["DE", "PL"],
    ["United Kingdom", "DE", "Poland"],
])
def test_preflight_accepts_explicit_supported_europe_names_and_codes(package, countries):
    options, brief = package
    payload = json.loads(brief.read_text())
    payload["target_market"]["countries"] = countries
    write(brief, payload)
    validate(**options)


@pytest.mark.parametrize("countries", [
    ["Nigeria"], ["NG"], ["Japan"], ["JP"], ["Poland", "Japan"],
    ["United States"], ["EMEA"], ["Europe"], ["ZZ"], [],
])
def test_preflight_rejects_non_europe_or_ambiguous_market_before_gateway(
    package, countries, monkeypatch,
):
    options, brief = package
    payload = json.loads(brief.read_text())
    payload["target_market"]["countries"] = countries
    write(brief, payload)
    gateway = Mock(side_effect=AssertionError("must not reach gateway"))
    monkeypatch.setattr(cli, "GoogleSheetsGateway", gateway)
    with pytest.raises(ValueError, match="strict country|requires at least one country"):
        validate(**options)
    gateway.assert_not_called()


def test_workflow_keeps_preflight_before_destination_and_no_mutating_sheet_path_for_europe():
    workflow = Path(".github/workflows/configure-client-delivery-profile.yml").read_text()
    standard, paired = workflow.split("- name: Preflight paired Europe before destination access", 1)
    assert "secrets.JOBSIFT_CLIENT_SHEET_REGISTRATION_JSON" in standard
    assert "secrets.JOBSIFT_EUROPE_SHEET_REGISTRATION_JSON" not in standard
    assert "secrets.JOBSIFT_EUROPE_SHEET_REGISTRATION_JSON" in paired
    assert "secrets.JOBSIFT_CLIENT_SHEET_REGISTRATION_JSON" not in paired
    assert "CONTROL_SCOPE" in paired
    assert paired.index("europe_profile_preflight") < paired.index("register-google-sheet-file")
    assert 'if [ "$CONTROL_SCOPE" = "paired_europe" ]; then sheet_args+=(--existing-only)' in paired
    assert 'if [ "$CONTROL_SCOPE" != "paired_europe" ]; then profile_args+=(--reconcile)' in paired
    assert "The paired Europe ID requires the explicit paired_europe path" in standard
    assert "group: jobsift-client-delivery-mutation" in workflow
