"""Backend-authoritative review projection for one prepared client batch."""

from __future__ import annotations

import json
import os
import re
from datetime import UTC, datetime
from pathlib import Path

from job_scout.deferred_review_store import DeferredReviewStore
from job_scout.delivery_profiles import (
    ClientDeliveryProfileStore,
    delivery_profile_control_id,
)
from job_scout.domain.daily_batch import BatchConflict
from job_scout.domain.models import MatchDecision
from job_scout.operator_clients import OperatorClientStore
from job_scout.operator_transport import seal_evidence, transport_key
from job_scout.posting_freshness import (
    delivery_posting_freshness_disposition,
    requires_staged_employer_proof,
)
from job_scout.provider_delivery_policy import greenhouse_export_link_held
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.factory import create_repository


def _age_hours(posted_at: datetime | None, observed_at: datetime) -> float | None:
    if posted_at is None:
        return None
    posted = posted_at.replace(tzinfo=posted_at.tzinfo or UTC).astimezone(UTC)
    return round((observed_at - posted).total_seconds() / 3600, 1)


def review_snapshot(repository, *, profile_id: str, batch_id: str) -> dict[str, object]:
    """Project review evidence without recomputing matching in the frontend."""
    profiles = ClientDeliveryProfileStore(repository)
    batches = DailyBatchStore(repository)
    profile = profiles.get_by_control_id(profile_id)
    result = batches.get(batch_id)

    expected_profile_id = delivery_profile_control_id(
        result.request.client_id,
        result.request.destination_id or "",
    )
    if (
        result.request.client_id != profile.client_id
        or result.request.destination_id != profile.destination_id
        or expected_profile_id != profile_id.strip().casefold()
    ):
        raise BatchConflict("batch does not belong to the selected delivery profile")

    with repository.connect() as connection:
        if getattr(connection, "is_postgres", False):
            connection.execute(
                "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
            )
            observation = connection.execute(
                "SELECT clock_timestamp()::text AS observed_at FROM daily_batches "
                "WHERE batch_id=?",
                (batch_id,),
            ).fetchone()
        else:
            connection.execute("BEGIN")
            observation = connection.execute(
                "SELECT strftime('%Y-%m-%dT%H:%M:%f+00:00','now') AS observed_at "
                "FROM daily_batches WHERE batch_id=?",
                (batch_id,),
            ).fetchone()
        if observation is None:
            raise BatchConflict("batch not found")
        observed_at = datetime.fromisoformat(str(observation["observed_at"]))
        result = DailyBatchStore._load(connection, batch_id)
        if (
            result.request.client_id != profile.client_id
            or result.request.destination_id != profile.destination_id
            or delivery_profile_control_id(
                result.request.client_id,
                result.request.destination_id or "",
            )
            != profile_id.strip().casefold()
        ):
            raise BatchConflict("batch does not belong to the selected delivery profile")
        item_rows = connection.execute(
            "SELECT ordinal,representative_job_id,evidence_sha256,export_row_json "
            "FROM daily_batch_items WHERE batch_id=? ORDER BY ordinal",
            (batch_id,),
        ).fetchall()
        candidates = batches._candidates(
            connection,
            result.request.client_id,
            tuple(item["representative_job_id"] for item in item_rows),
            result.request.destination,
            result.request.match_scope_id,
        )
        candidates_by_id = {candidate.job.id: candidate for candidate in candidates}
        employer_history_held = {
            candidate.job.id for candidate in candidates
            if batches._has_bound_employer_proof(result.request, candidate.job)
            and batches._employer_history_held(connection, candidate.job, batch_id=result.batch_id)
        }
        delivered_groups = batches._delivered_groups(
            connection,
            (candidate.group_id for candidate in candidates),
            result.request.client_id,
            result.request.destination,
        )
        journal = connection.execute(
            "SELECT export_before_sha256,export_after_sha256 FROM daily_batches "
            "WHERE batch_id=?",
            (batch_id,),
        ).fetchone()

    recovery_required = bool(
        journal
        and (
            journal["export_before_sha256"] is not None
            or journal["export_after_sha256"] is not None
        )
    )
    selectable = {MatchDecision.STRONG_MATCH, MatchDecision.POSSIBLE_MATCH}
    if result.request.include_needs_review:
        selectable.add(MatchDecision.NEEDS_REVIEW)

    items: list[dict[str, object]] = []
    all_release_ready = result.status == "prepared" and not recovery_required
    require_original_proof = result.request.original_publication_proofs is not None
    for item in item_rows:
        candidate = candidates_by_id[item["representative_job_id"]]
        export = json.loads(item["export_row_json"])
        evidence_verified = candidate.evidence_sha256 == item["evidence_sha256"]
        job = candidate.job
        proof = result.request.publication_proof_for(job.id, job.source)
        requires_proof = result.request.requires_publication_proof(job.source) or requires_staged_employer_proof(job)
        freshness = delivery_posting_freshness_disposition(
            job=job,
            proof=proof,
            require_original_proof=requires_proof,
            max_age_hours=result.request.max_posting_age_hours,
            unknown_policy=result.request.unknown_posting_age_policy,
            evaluated_at=observed_at,
        )
        release_ready = (
            evidence_verified
            and not candidate.lifecycle_blocks_publication
            and not greenhouse_export_link_held(job)
            and not candidate.greenhouse_pair_held
            and freshness is None
            and not candidate.historical and job.id not in employer_history_held
            and candidate.group_id not in delivered_groups
            and candidate.match.decision in selectable
            and (not (result.request.requires_strong_posting_proof(job.source) or requires_staged_employer_proof(job))
                 or candidate.match.decision is MatchDecision.STRONG_MATCH)
        )
        all_release_ready = all_release_ready and release_ready

        warnings: list[str] = []
        if not evidence_verified:
            warnings.append("Job or match evidence changed after this review batch was prepared.")
        if candidate.greenhouse_pair_held:
            warnings.append("Conflicting exact Greenhouse vacancy identity; delivery is held.")
        if candidate.lifecycle_blocks_publication:
            warnings.append("The employer posting is closed or may no longer be accepting applications.")
        if greenhouse_export_link_held(job):
            warnings.append("The employer application link does not identify the posted vacancy.")
        if freshness == "stale_posting":
            warnings.append("This job is now older than the client's freshness limit.")
        elif freshness == "posting_age_unknown":
            warnings.append("Posting age is unknown and the client policy does not allow unknown age.")
        elif freshness == "posting_time_invalid":
            warnings.append("The posting time is invalid for delivery.")
        if job.source == "recruitee" and requires_proof and proof is not None and freshness is None:
            warnings.append("Employer publication day is verified within the freshness window; exact posting time and age are unknown.")
        if candidate.historical or job.id in employer_history_held:
            warnings.append("This job now appears in the client's prior-surfacing history.")
        if candidate.group_id in delivered_groups:
            warnings.append("An equivalent job has already been delivered to this destination.")
        if candidate.match.decision is MatchDecision.NEEDS_REVIEW:
            warnings.append("The deterministic matcher requires human review for this job.")
        elif candidate.match.decision not in selectable or (
            (result.request.requires_strong_posting_proof(job.source) or requires_staged_employer_proof(job))
            and candidate.match.decision is not MatchDecision.STRONG_MATCH
        ):
            warnings.append("This job is no longer eligible under the prepared batch policy.")

        displayed_posted_at = job.posted_at
        if requires_proof:
            displayed_posted_at = (
                proof.publication_at
                if proof is not None
                and freshness not in {"posting_age_unknown", "posting_time_invalid"}
                else None
            )
        items.append(
            {
                "ordinal": item["ordinal"],
                "title": str(export.get("Job Title", "")).strip(),
                "company": str(export.get("Company Name", "")).strip(),
                "application_link": str(export.get("Job Link", "")).strip() or None,
                "source": str(export.get("Job Platform", "")).strip() or job.source,
                "posted_at": displayed_posted_at.isoformat() if displayed_posted_at else None,
                "age_hours": _age_hours(displayed_posted_at, observed_at),
                "location": job.location_text
                or ", ".join(part for part in (job.city, job.region, job.country) if part)
                or None,
                "remote_status": job.remote_status.value,
                "decision": candidate.match.decision.value,
                "matched_reasons": (
                    list(candidate.match.matched_reasons) if evidence_verified else []
                ),
                "review_reasons": (
                    list(candidate.match.rejection_reasons) if evidence_verified else []
                ),
                "evidence_verified": evidence_verified,
                "release_ready": release_ready,
                "warnings": warnings,
            }
        )

    return {
        "schema_version": "operator-review-v1",
        "observed_at": observed_at.isoformat(),
        "profile_id": profile_id.strip().casefold(),
        "operator_managed": (
            OperatorClientStore(repository).get_for_profile(
                profile.client_id,
                profile.destination_id,
            )
            is not None
        ),
        "batch_id": result.batch_id,
        "generation_id": result.generation_id,
        "batch_status": result.status,
        "selected_count": result.selected_count,
        "requested_quota": result.request.requested_quota,
        "freshness_limit_hours": (
            min(result.request.max_posting_age_hours or 72, 72)
            if require_original_proof
            else result.request.max_posting_age_hours
        ),
        "safe_to_release": all_release_ready,
        "recovery_required": recovery_required,
        "error": result.error,
        "items": items,
    }



def deferred_review_snapshot(
    repository, *, profile_id: str, key: bytes, as_of: datetime,
) -> dict[str, object]:
    """Read-only owner view; never constructs an order, batch, or release control."""
    items = DeferredReviewStore(repository, profile_id=profile_id, key=key).read(as_of=as_of)
    return {
        "schema_version": "operator-deferred-review-v1",
        "profile_id": profile_id,
        "items": [
            {
                "title": item.title,
                "company": item.employer,
                "application_link": item.canonical_url,
                "expires_at": item.expires_at.isoformat(),
            }
            for item in items
        ],
    }


_REQUEST_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
_REVIEW_CONTEXT = "jobsift-client-review-v1:"
_MAX_SNAPSHOT_BYTES = 8 * 1024 * 1024
_CHUNK_CHARS = 8192


def sealed_review_log(
    payload: dict[str, object], *, request_id: str, key: bytes, deferred: bool = False,
) -> tuple[str, ...]:
    """Emit only encrypted review evidence, bound to this review request."""
    if _REQUEST_ID.fullmatch(request_id) is None:
        raise ValueError("Invalid review request ID.")
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    if len(encoded) > _MAX_SNAPSHOT_BYTES:
        raise ValueError("Review evidence exceeds its transport limit.")
    context = "jobsift-client-deferred-review-v1:" if deferred else _REVIEW_CONTEXT
    envelope = seal_evidence(key, encoded, context=context + request_id)
    chunks = [envelope[i:i + _CHUNK_CHARS] for i in range(0, len(envelope), _CHUNK_CHARS)]
    return tuple(
        f"JOBSIFT_SEALED_REVIEW={request_id}:{i + 1}/{len(chunks)}:{chunk}"
        for i, chunk in enumerate(chunks)
    )


def main() -> None:
    profile_id = os.getenv("JOBSIFT_PROFILE_CONTROL_ID", "").strip()
    batch_id = os.getenv("JOBSIFT_REVIEW_BATCH_ID", "").strip()
    request_id = os.getenv("JOBSIFT_REVIEW_REQUEST_ID", "").strip().lower()
    kind = os.getenv("JOBSIFT_REVIEW_EVIDENCE_KIND", "") or "batch"
    if (
        not profile_id or _REQUEST_ID.fullmatch(request_id) is None
        or kind not in {"batch", "deferred"} or (kind == "batch") != bool(batch_id)
        or (kind == "deferred" and os.getenv("JOBSIFT_DEFERRED_REVIEW_READ_ENABLED") != "1")
    ):
        raise SystemExit("This Review request is not authorized.")
    key = transport_key(os.getenv("JOBSIFT_PROVISIONING_KEY", "").strip())
    if key is None:
        raise SystemExit("Secure review transport is not configured.")
    try:
        repository = create_repository(
            Path(os.getenv("JOBSIFT_DATABASE", "/tmp/jobsift.sqlite3")),
            initialized_only=True,
        ) if kind == "deferred" else create_repository(Path(os.getenv("JOBSIFT_DATABASE", "/tmp/jobsift.sqlite3")))
        payload = (
            deferred_review_snapshot(repository, profile_id=profile_id, key=key, as_of=datetime.now(UTC))
            if kind == "deferred" else review_snapshot(repository, profile_id=profile_id, batch_id=batch_id)
        )
        lines = sealed_review_log(payload, request_id=request_id, key=key, deferred=kind == "deferred")
    except Exception:  # noqa: BLE001 - do not echo private backend errors to a public log
        # Actions logs are public; even internal errors may include row values.
        raise SystemExit("JobSift could not read and protect review evidence.") from None
    for line in lines:
        print(line)


if __name__ == "__main__":
    main()
