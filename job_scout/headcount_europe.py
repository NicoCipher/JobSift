"""Resolve the one approved paired-Europe Headcount brief without mutating state."""

import json
from pathlib import Path
from types import SimpleNamespace

from job_scout.delivery_destinations import ClientSheetDestinationStore
from job_scout.domain.models import SearchBrief
from job_scout.europe_brief_policy import EUROPE_CLIENT_ID, approved_europe_brief
from job_scout.operator_clients import provisioning_payload_sha256
from job_scout.profile_delivery_runner import resolve_plan
from job_scout.search_brief import load_search_brief
from job_scout.sourcing_plan import load_sourcing_plan
from job_scout.strict_release_guard import _scope_errors


def load_active_europe_brief(repository, *, plan_dir: Path) -> SearchBrief | None:
    """Missing, paused, ambiguous or inconsistent state never grants EU discovery."""
    db_kind = SimpleNamespace(is_postgres=bool(getattr(repository, "remote_url", None)))
    try:
        with repository.connect() as connection:
            profiles = connection.execute(
                "SELECT destination_id,sourcing_plan_id,status FROM client_delivery_profiles "
                "WHERE client_id=? LIMIT 2",
                (EUROPE_CLIENT_ID,),
            ).fetchall()
            if len(profiles) != 1 or profiles[0]["status"] != "active":
                return None
            profile = profiles[0]
            destination = connection.execute(
                "SELECT * FROM client_sheet_destinations WHERE client_id=? AND destination_id=? "
                "AND status='ready'",
                (EUROPE_CLIENT_ID, profile["destination_id"]),
            ).fetchone()
            if destination is None:
                return None
            if ClientSheetDestinationStore._from_row(destination).purpose != "verified":
                return None
            # A present managed row must match exactly. A mismatch is not
            # permission to fall back to a file plan with different rules.
            managed = None
            if connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='operator_clients'"
            ).fetchone():
                managed = connection.execute(
                    "SELECT destination_id,sourcing_plan_id,search_brief_json,brief_sha256,brief_revision "
                    "FROM operator_clients WHERE client_id=?",
                    (EUROPE_CLIENT_ID,),
                ).fetchone()
            if managed is not None:
                if (
                    managed["destination_id"] != profile["destination_id"]
                    or managed["sourcing_plan_id"] != profile["sourcing_plan_id"]
                    or managed["brief_revision"] < 1
                ):
                    return None
                payload = json.loads(managed["search_brief_json"])
                # Keep the stored JSON array order: rebuilding Pydantic sets in
                # another process can reorder equivalent countries/modes.
                if provisioning_payload_sha256(payload) != managed["brief_sha256"]:
                    return None
                brief = SearchBrief.model_validate(payload)
            else:
                # The fixed paused-profile provisioning lane pins this file-plan ID.
                if profile["sourcing_plan_id"] != EUROPE_CLIENT_ID:
                    return None
                plan_path = resolve_plan(plan_dir, EUROPE_CLIENT_ID)
                plan = load_sourcing_plan(plan_path)
                brief = load_search_brief((plan_path.parent / plan.search_brief).resolve())
            return brief if approved_europe_brief(brief) else None
    except _scope_errors(db_kind):
        # Keep private paths/Sheet bindings out of the public discovery report.
        return None
