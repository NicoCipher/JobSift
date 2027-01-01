"""Globally assemble already-evaluated supply; never collect or invoke the matcher."""

from __future__ import annotations

from datetime import UTC
from pathlib import Path

from job_scout.dedupe.resolver import representative_key
from job_scout.delivery_destinations import (
    ClientSheetDestinationStore,
    parse_logical_destination,
)
from job_scout.domain.daily_batch import (
    BatchConflict,
    DailyBatchCounts,
    DailyBatchRequest,
    DailyBatchResult,
    RetryableDestinationConflict,
)
from job_scout.domain.models import MatchDecision
from job_scout.export.batch_csv import destination_lock, file_digest, plan_csv, publish_csv
from job_scout.export.batch_sheets import (
    BatchSheetPublisher,
    ClientSheetPublisher,
    GoogleSheetsGateway,
    SheetsGateway,
    parse_sheet_destination,
)
from job_scout.export.csv_exporter import export_row, yubhub_credit_held
from job_scout.posting_freshness import (
    delivery_posting_freshness_disposition,
    requires_staged_employer_proof,
)
from job_scout.provider_delivery_policy import (
    greenhouse_export_link_held,
    known_duplicate_or_stale_posting,
    source_publish_allowed,
)
from job_scout.storage.daily_batches import (
    DailyBatchStore,
    require_paired_registered_sheet,
)
from job_scout.storage.sqlite import SQLiteRepository


def _timestamp(value) -> float:
    if value is None:
        return 0.0
    return value.replace(tzinfo=value.tzinfo or UTC).timestamp()


def _delivery_priority_key(candidate):
    decision_rank = {
        MatchDecision.STRONG_MATCH: 0,
        MatchDecision.POSSIBLE_MATCH: 1,
        MatchDecision.NEEDS_REVIEW: 2,
    }.get(candidate.match.decision, 3)
    score = candidate.match.score if candidate.match.score is not None else -1
    return (
        decision_rank,
        -score,
        -_timestamp(candidate.job.posted_at),
        -_timestamp(candidate.job.updated_at),
        representative_key(candidate.job),
    )


def _freshness_disposition(request, candidate) -> str | None:
    job = candidate.job
    from job_scout.compact_core_proof import CoreCompactPublicationProof, requires_compact_proof

    mandatory_only = False
    if requires_compact_proof(job):
        proof = request.publication_proof_for(job.id, job.source)
        if not isinstance(proof, CoreCompactPublicationProof) or not proof.matches_request_match(request, candidate.match):
            return "provider_publication_paused"
        mandatory_only = proof.mandatory_only_verified is not None
    if candidate.lifecycle_blocks_publication:
        return "posting_closed"
    if candidate.greenhouse_pair_held or yubhub_credit_held(job):
        return "provider_publication_paused"
    if (
        (request.requires_strong_posting_proof(job.source) or requires_staged_employer_proof(job))
        and candidate.match.decision is not MatchDecision.STRONG_MATCH and not mandatory_only
    ):
        return "provider_publication_paused"
    if greenhouse_export_link_held(job) or not source_publish_allowed(job.source, request) or known_duplicate_or_stale_posting(
        job.source, job.source_board_id, job.source_job_id,
    ):
        return "provider_publication_paused"
    return delivery_posting_freshness_disposition(
        job=candidate.job,
        proof=request.publication_proof_for(candidate.job.id, candidate.job.source),
        require_original_proof=request.requires_publication_proof(candidate.job.source),
        max_age_hours=request.max_posting_age_hours,
        unknown_policy=request.unknown_posting_age_policy,
        evaluated_at=request.freshness_evaluated_at,
    )

def _assemble(request, candidates):
    confirmed_decisions = {MatchDecision.STRONG_MATCH, MatchDecision.POSSIBLE_MATCH}
    selectable_decisions = set(confirmed_decisions)
    if request.include_needs_review:
        selectable_decisions.add(MatchDecision.NEEDS_REVIEW)
    eligible = [v for v in candidates if v.match.decision in selectable_decisions]
    groups = {}
    for v in eligible:
        groups.setdefault(v.group_id, []).append(v)

    historical = {group for group, members in groups.items() if any(v.historical for v in members)}
    delivered = {
        group
        for group, members in groups.items()
        if group not in historical and any(v.delivered for v in members)
    }
    delivery_fresh_groups = {
        group: members
        for group, members in groups.items()
        if group not in historical | delivered
    }

    candidate_freshness = {
        v.job.id: _freshness_disposition(request, v)
        for members in delivery_fresh_groups.values()
        for v in members
    }
    qualified_members = {
        group: [v for v in members if candidate_freshness[v.job.id] is None]
        for group, members in delivery_fresh_groups.items()
    }
    suppressed_reason = {}
    for group, members in delivery_fresh_groups.items():
        if qualified_members[group]:
            continue
        reasons = {candidate_freshness[v.job.id] for v in members}
        # An already closed alias should not hide why another alias is held.
        if len(reasons) > 1:
            reasons.discard("posting_closed")
        suppressed_reason[group] = (
            "provider_publication_paused"
            if reasons == {"provider_publication_paused"}
            else "posting_closed"
            if reasons == {"posting_closed"}
            else "posting_time_invalid"
            if "posting_time_invalid" in reasons
            else "posting_age_unknown"
            if "posting_age_unknown" in reasons
            else "stale_posting"
        )

    stale_groups = {
        group for group, reason in suppressed_reason.items() if reason == "stale_posting"
    }
    unknown_age_groups = {
        group for group, reason in suppressed_reason.items() if reason == "posting_age_unknown"
    }
    invalid_time_groups = {
        group for group, reason in suppressed_reason.items() if reason == "posting_time_invalid"
    }

    fresh = {
        group: min(members, key=lambda v: representative_key(v.job))
        for group, members in qualified_members.items()
        if members
    }

    cooldown_groups = {
        group for group, candidate in fresh.items() if candidate.employer_recently_delivered
    }
    available = {
        group: candidate for group, candidate in fresh.items() if group not in cooldown_groups
    }
    available_employers = {candidate.employer_key for candidate in available.values()}

    company_cap_groups: set[str] = set()
    if request.max_jobs_per_employer_per_batch is None:
        ordered_pool = [(group, available[group]) for group in sorted(available)]
    else:
        by_employer = {}
        for group, candidate in available.items():
            by_employer.setdefault(candidate.employer_key, []).append((group, candidate))
        for members in by_employer.values():
            members.sort(key=lambda item: (_delivery_priority_key(item[1]), item[0]))

        cap = request.max_jobs_per_employer_per_batch
        retained_by_employer = {}
        for employer, members in by_employer.items():
            retained_by_employer[employer] = members[:cap]
            company_cap_groups.update(group for group, _ in members[cap:])

        employer_order = sorted(
            retained_by_employer,
            key=lambda employer: (
                _delivery_priority_key(retained_by_employer[employer][0][1]),
                employer,
            ),
        )
        ordered_pool = []
        for position in range(cap):
            for employer in employer_order:
                members = retained_by_employer[employer]
                if position < len(members):
                    ordered_pool.append(members[position])

    selected_pairs = ordered_pool[: request.requested_quota]
    selected = [candidate for _, candidate in selected_pairs]
    selected_jobs = {v.job.id for v in selected}
    selected_groups = {group for group, _ in selected_pairs}

    dispositions = {}
    for v in candidates:
        freshness_reason = candidate_freshness.get(v.job.id)
        dispositions[v.job.id] = (
            v.match.decision.value
            if v.match.decision not in selectable_decisions
            else "historical"
            if v.group_id in historical
            else "prior_delivery"
            if v.group_id in delivered
            else freshness_reason
            if freshness_reason is not None
            else "employer_cooldown"
            if v.group_id in cooldown_groups
            else "company_duplicate_in_batch"
            if v.group_id in company_cap_groups
            else "selected_representative"
            if v.job.id in selected_jobs
            else "practical_duplicate"
            if v.group_id in selected_groups
            else "outside_quota"
        )

    counts = DailyBatchCounts(
        candidate_postings=len(candidates),
        match_eligible_postings=sum(
            v.match.decision in confirmed_decisions for v in candidates
        ),
        needs_review_postings=sum(
            v.match.decision is MatchDecision.NEEDS_REVIEW for v in candidates
        ),
        rejected_postings=sum(v.match.decision is MatchDecision.REJECT for v in candidates),
        selection_eligible_postings=len(eligible),
        match_eligible_groups=len(
            {v.group_id for v in candidates if v.match.decision in confirmed_decisions}
        ),
        selection_eligible_groups=len(groups),
        historically_suppressed_groups=len(historical),
        previously_delivered_groups=len(delivered),
        duplicate_postings_collapsed=len(eligible) - len(groups),
        fresh_eligible_groups=len(delivery_fresh_groups),
        fresh_eligible_employers=len(available_employers),
        employer_cooldown_suppressed_groups=len(cooldown_groups),
        stale_posting_suppressed_groups=len(stale_groups),
        unknown_age_suppressed_groups=len(unknown_age_groups),
        invalid_time_suppressed_groups=len(invalid_time_groups),
        provider_paused_suppressed_groups=sum(
            reason == "provider_publication_paused" for reason in suppressed_reason.values()
        ),
        closed_posting_suppressed_groups=sum(
            reason == "posting_closed" for reason in suppressed_reason.values()
        ),
        company_cap_suppressed_groups=len(company_cap_groups),
        selected_groups=len(selected),
    )
    return counts, selected, dispositions, [export_row(v.job) for v in selected]


def prepare_daily_batch(
    *,
    repository: SQLiteRepository,
    request: DailyBatchRequest,
) -> DailyBatchResult:
    # CSV paths resolve as in run_pipeline; Sheets destinations have stable URI identity.
    destination = request.destination
    if destination.startswith("gsheet:"):
        parse_sheet_destination(destination)
    elif destination.startswith("client-sheet:"):
        destination_id = parse_logical_destination(destination)
        if request.destination_id != destination_id:
            raise ValueError("client destination ID does not match destination URI")
        if request.destination_config_sha256 is None:
            raise ValueError("client destination requires a frozen config hash")
    elif "://" in destination:
        raise ValueError("unsupported batch destination")
    else:
        destination = str(Path(destination).resolve())
    request = DailyBatchRequest.model_validate({**request.model_dump(), "destination": destination})
    from job_scout.strict_release_guard import active_binding, matches

    binding = active_binding()
    store = (
        DailyBatchStore(repository, initialize=False)
        if binding is not None and matches(binding, request.client_id, request.destination_id)
        else DailyBatchStore(repository)
    )
    return store.prepare(request, _assemble)


def finalize_daily_batch(
    *,
    repository: SQLiteRepository,
    batch_id: str,
    sheets_gateway: SheetsGateway | None = None,
    expected_generation_id: str | None = None,
    reconcile_only: bool = False,
    confirmed_existing_only: bool = False,
    expected_profile_control_sha256: str | None = None,
    static_auto_control=None,
) -> DailyBatchResult:
    if confirmed_existing_only and (not reconcile_only or expected_generation_id is None):
        raise ValueError("confirmed-only recovery requires an exact generation and reconcile-only mode")
    from job_scout.strict_release_guard import active_binding

    binding = active_binding()
    if static_auto_control is not None and (
        binding is None or binding.authority != "file" or expected_generation_id is None
        or reconcile_only or confirmed_existing_only or expected_profile_control_sha256 is not None
    ):
        raise ValueError("static automatic commitment requires exact file-authorized fresh append")
    initialized_only = confirmed_existing_only or binding is not None or static_auto_control is not None
    store = (
        DailyBatchStore(repository, initialize=False)
        if initialized_only else DailyBatchStore(repository)
    )
    result = store.get(batch_id)
    generation_id = DailyBatchStore._require_generation(
        result, expected_generation_id
    )
    if static_auto_control is not None and not result.request.destination.startswith("client-sheet:"):
        raise ValueError("static automatic commitment requires registered Sheet")
    if result.status == "delivered":
        return result
    require_paired_registered_sheet(result.request.client_id, result.request.destination)
    require_original_proof = result.request.uses_bound_publication_proof
    if expected_profile_control_sha256 is not None and (
        reconcile_only or not result.request.destination.startswith("client-sheet:")
        or result.request.managed_proof_delivery_mode != "auto"
    ):
        raise ValueError("automatic control commitment requires an automatic registered fresh append")
    if reconcile_only and not result.request.destination.startswith("client-sheet:"):
        raise ValueError("reconcile-only is supported for registered client Sheets")
    if result.request.destination.startswith("gsheet:"):
        try:
            publisher = BatchSheetPublisher(result, sheets_gateway or GoogleSheetsGateway())
            return store.finalize(
                batch_id,
                publisher.plan,
                publisher.inspect,
                publisher.publish,
                expected_generation_id=generation_id,
                publish_checked=publisher.publish,
            )
        except BatchConflict as error:
            if str(error).startswith("prepared posting is no longer fresh at delivery:"):
                return store.fail(
                    batch_id,
                    error,
                    expected_generation_id=generation_id,
                )
            raise
        except (OSError, ValueError) as error:
            return store.fail(
                batch_id,
                error,
                expected_generation_id=generation_id,
            )
    if result.request.destination.startswith("client-sheet:"):
        try:
            destination_id = parse_logical_destination(result.request.destination)
            destination_store = (
                ClientSheetDestinationStore(repository, initialize=False)
                if initialized_only else ClientSheetDestinationStore(repository)
            )
            destination = destination_store.get(result.request.client_id, destination_id)
            publisher = ClientSheetPublisher(
                result,
                sheets_gateway or GoogleSheetsGateway(),
                destination,
            )
            return store.finalize(
                batch_id,
                publisher.plan,
                publisher.inspect,
                publisher.publish,
                expected_generation_id=generation_id,
                reconcile_only=reconcile_only,
                publish_checked=publisher.publish,
                **({"confirmed_existing_only": True} if confirmed_existing_only else {}),
                **({"expected_profile_control_sha256": expected_profile_control_sha256}
                   if expected_profile_control_sha256 is not None else {}),
                **({"static_auto_control": static_auto_control} if static_auto_control is not None else {}),
                **({"after_commit": publisher.project_confirmed_dates}
                   if not reconcile_only and publisher.project_date else {}),
            )
        except RetryableDestinationConflict:
            raise
        except (BatchConflict, OSError, ValueError) as error:
            if confirmed_existing_only:
                raise
            return store.fail(
                batch_id, error, expected_generation_id=generation_id
            )
    path = Path(result.request.destination)

    def publish_checked(rows, before, after, before_append):
        return publish_csv(path, rows, before, after, before_append=before_append)

    try:
        with destination_lock(path):
            return store.finalize(
                batch_id,
                lambda rows: plan_csv(path, rows),
                lambda: file_digest(path),
                lambda rows, before, after: publish_csv(path, rows, before, after),
                expected_generation_id=generation_id,
                **({"publish_checked": publish_checked} if require_original_proof else {}),
            )
    except OSError as error:
        return store.fail(
            batch_id,
            error,
            expected_generation_id=generation_id,
        )
