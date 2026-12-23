"""Validate the explicit paired-Europe configuration before any remote operation."""

from __future__ import annotations

import argparse
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from job_scout.delivery_destinations import (
    DELIVERY_FIELDS,
    ClientSheetRegistrationRequest,
    spreadsheet_id_from_value,
)
from job_scout.europe_brief_policy import EUROPE_CLIENT_ID, approved_europe_brief
from job_scout.profile_delivery_runner import resolve_plan
from job_scout.search_brief import load_search_brief
from job_scout.sourcing_plan import load_sourcing_plan

_REQUIRED_COLUMNS = {"Job Title", "Company Name", "Job Link"}


def validate(
    *,
    registration_file: Path,
    plan_path: Path,
    plan_dir: Path,
    daily_quota: int,
    status: str,
    delivery_mode: str,
    timezone: str,
) -> None:
    """No credentials, database creation, API clients, or Sheet mutation."""
    if status != "paused" or delivery_mode != "review":
        raise ValueError("paired Europe must be configured paused and review-only")
    if not 1 <= daily_quota <= 2000:
        raise ValueError("invalid daily quota")
    ZoneInfo(timezone)
    registration = ClientSheetRegistrationRequest.model_validate_json(
        registration_file.read_text(encoding="utf-8")
    )
    if registration.client_id != EUROPE_CLIENT_ID:
        raise ValueError("paired Europe requires the fixed client ID")
    fields = set(registration.column_mapping)
    if not _REQUIRED_COLUMNS <= fields or not fields <= set(DELIVERY_FIELDS):
        raise ValueError("invalid required destination column mapping")
    spreadsheet_id_from_value(registration.spreadsheet)
    plan_path, plan_dir = plan_path.resolve(), plan_dir.resolve()
    if plan_path.parent != plan_dir:
        raise ValueError("paired Europe requires a plan in the runtime sourcing-plan directory")
    plan = load_sourcing_plan(plan_path)
    if plan.plan_id != EUROPE_CLIENT_ID or resolve_plan(plan_dir, plan.plan_id) != plan_path:
        raise ValueError("paired Europe plan must resolve uniquely under the fixed ID")
    brief_path = (plan_path.parent / plan.search_brief).resolve()
    brief = load_search_brief(brief_path)
    if brief.client_id != EUROPE_CLIENT_ID:
        raise ValueError("paired Europe plan and SearchBrief client IDs must match")
    if not approved_europe_brief(brief):
        raise ValueError("paired Europe requires the approved strict country and delivery rules")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--registration-file", type=Path, required=True)
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--plan-dir", type=Path, default=Path("config/sourcing_plans"))
    parser.add_argument("--daily-quota", type=int, required=True)
    parser.add_argument("--status", required=True)
    parser.add_argument("--delivery-mode", required=True)
    parser.add_argument("--timezone", required=True)
    args = parser.parse_args()
    try:
        validate(
            registration_file=args.registration_file, plan_path=args.plan,
            plan_dir=args.plan_dir, daily_quota=args.daily_quota, status=args.status,
            delivery_mode=args.delivery_mode, timezone=args.timezone,
        )
    except (OSError, ValueError, ZoneInfoNotFoundError):
        # Never expose a private path, column name, workbook/tab or payload in CI.
        parser.error("paired Europe preflight rejected configuration; inspect private inputs")
    print("Paired Europe paused configuration verified.")


if __name__ == "__main__":
    main()
