"""Bounded consumer of existing automatic verified receipts; never prepare new jobs."""
from __future__ import annotations

import argparse
import json
import os
import re
from pathlib import Path

from job_scout.deferred_review_store import PRIVATE_REVIEW_ERRORS
from job_scout.delivery_destinations import ClientSheetDestinationStore
from job_scout.delivery_profiles import ClientDeliveryProfileStore
from job_scout.export.batch_sheets import GoogleSheetsGateway
from job_scout.orchestration.daily_batch import finalize_daily_batch
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.factory import create_repository
from job_scout.strict_release_guard import active_binding

MAX_RECEIPTS = 2  # The same existing regional delivery lanes; one per profile in normal state.


def _eligible_sql(connection, columns, limit):
    # Only exact existing verified automatic receipts, never a new match or
    # a pending Review preview. A journaled failure remains recoverable.
    mode = ("b.request_json::jsonb->>'managed_proof_delivery_mode'" if getattr(connection,"is_postgres",False)
            else "json_extract(b.request_json,'$.managed_proof_delivery_mode')")
    return connection.execute(
        f"SELECT {columns} FROM daily_batches b JOIN client_delivery_profiles p "
        "ON b.client_id=p.client_id AND b.destination=('client-sheet://' || p.destination_id) "
        "JOIN client_sheet_destinations d ON p.client_id=d.client_id AND p.destination_id=d.destination_id "
        "WHERE b.purpose='verified' AND b.selected_count>0 AND b.generation_id IS NOT NULL "
        "AND b.status!='delivered' "
        "AND ((p.status='active' AND p.delivery_mode='auto' AND "
        "(b.status='prepared' OR b.export_after_sha256 IS NOT NULL)) OR "
        "(b.delivered_at IS NULL AND b.export_before_sha256 IS NOT NULL AND b.export_after_sha256 IS NOT NULL)) "
        "AND d.status='ready' AND d.purpose='verified' "
        f"AND {mode}='auto' ORDER BY b.assembled_at,b.batch_id LIMIT ?",(limit,))


def has_pending_auto_proofs(repository):
    """Planner's one-bit read, never hydrate payloads or initialize new state."""
    try:
        with repository.connect() as connection:
            return _eligible_sql(connection,"1",1).fetchone() is not None
    except (*PRIVATE_REVIEW_ERRORS,RuntimeError):
        raise RuntimeError("idle proof receipt metadata unavailable") from None


def consume_pending_auto_proofs(repository,*,gateway_factory=GoogleSheetsGateway):
    """Read at most two exact receipt IDs; guard and finalize through the existing writer."""
    if active_binding() is not None:
        raise ValueError("idle proof consumer incompatible with strict bound release")
    with repository.connect() as connection:
        identities=_eligible_sql(connection,"b.batch_id,b.generation_id",MAX_RECEIPTS).fetchall()
    store=DailyBatchStore(repository,initialize=False)
    profiles=ClientDeliveryProfileStore(repository)
    outcomes=[]
    gateway=None
    for identity in identities:
        try:
            batch=store.get(identity["batch_id"])
            if (batch.generation_id!=identity["generation_id"] or batch.status=="delivered"
                    or batch.selected_count<1 or batch.request.managed_proof_delivery_mode!="auto"
                    or not batch.request.uses_bound_publication_proof or batch.request.include_needs_review):
                outcomes.append("held")
                continue
            profile=profiles.get(batch.request.client_id,batch.request.destination_id)
            if profile.status!="active" or profile.delivery_mode!="auto":
                # A pause or mode change must stop all new sends. It does
                # not erase an earlier possibly landed automatic append.
                # Check its exact journal and registration before obtaining
                # a gateway; use confirmed-only recovery without importing
                # other visible links or authorizing a new append.
                before, after = store.export_journal(
                    batch.batch_id, expected_generation_id=batch.generation_id,
                )
                if (before == after or not all(isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value)
                                               for value in (before, after))):
                    outcomes.append("held")
                    continue
                destination = ClientSheetDestinationStore(repository, initialize=False).get(
                    profile.client_id, profile.destination_id,
                )
                if (destination.status != "ready" or destination.purpose != "verified"
                        or destination.config_sha256 != batch.request.destination_config_sha256):
                    outcomes.append("held")
                    continue
                if gateway is None:
                    gateway = gateway_factory()
                recovered = finalize_daily_batch(
                    repository=repository, batch_id=batch.batch_id,
                    expected_generation_id=identity["generation_id"], sheets_gateway=gateway,
                    reconcile_only=True, confirmed_existing_only=True,
                )
                outcomes.append("delivered" if recovered.status == "delivered" else "held")
                continue
            if gateway is None:gateway=gateway_factory()
            checked,_,_=profiles.guard_batch_release(profile,batch.batch_id,gateway=gateway)
            if checked.generation_id!=identity["generation_id"]:
                outcomes.append("held")
                continue
            result=finalize_daily_batch(repository=repository,batch_id=batch.batch_id,
                expected_generation_id=identity["generation_id"],sheets_gateway=gateway)
            outcomes.append("delivered" if result.status=="delivered" else "held")
        except (*PRIVATE_REVIEW_ERRORS,RuntimeError):
            # No profile, job, link, destination or raw exception in CI output.
            outcomes.append("held")
    return {"mode":"existing_auto_proof_receipts_only","considered":len(identities),
            "delivered_receipts":outcomes.count("delivered"),"held_receipts":outcomes.count("held")}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database",type=Path,required=True)
    args=parser.parse_args()
    if (os.getenv("JOBSIFT_IDLE_PROOF_AUTHORIZED")!="true" or os.getenv("GITHUB_EVENT_NAME")!="schedule"
            or os.getenv("GITHUB_REF")!="refs/heads/main" or os.getenv("GITHUB_RUN_ATTEMPT")!="1"
            or os.getenv("JOBSIFT_PERSISTENCE_BACKEND")!="postgres" or not os.getenv("NEON_DATABASE_URL")):
        parser.error("idle receipt consumer requires the existing protected scheduled invocation")
    try:
        result=consume_pending_auto_proofs(create_repository(args.database,initialized_only=True))
    except (*PRIVATE_REVIEW_ERRORS,RuntimeError):
        parser.error("idle proof receipt consumer held")
    print(json.dumps(result,sort_keys=True))
    if result["held_receipts"]:raise SystemExit(1)


if __name__=="__main__":
    main()
