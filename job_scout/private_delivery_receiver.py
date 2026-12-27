"""Shared candidate validation, compact staging and the disposable receiver.

The fixture entry point accepts only local SQLite and mock employer transport.
The separately admitted managed receiver reuses the exact detail and form
checks. Neither an encrypted artifact nor a receipt scope establishes sender
identity, resource admission or permission to release a Sheet row.
"""

import hashlib
import json
import re
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta

import httpx

from job_scout.application_proof import _exact, probe_application
from job_scout.delivery_destinations import ClientSheetDestinationStore
from job_scout.delivery_profiles import ClientDeliveryProfileStore, delivery_profile_control_id
from job_scout.exact_core_posting import (
    DiscoveryOrigin,
    ExactPostingRequest,
    observe_exact_core_posting,
)
from job_scout.headcountlabs import HEADCOUNTLABS_ATTRIBUTION
from job_scout.mandatory_only_match import blank_optional_preferences, mandatory_only_match
from job_scout.matching.matcher import MATCHER_VERSION, match_job
from job_scout.review_evidence import _stable_brief_fingerprint
from job_scout.storage.source_discovery import SourceDiscoveryStore
from job_scout.storage.sqlite import SQLiteRepository


class PrivateDeliveryHeld(ValueError):
    """Fixed non-identifying hold."""


def _hold():
    raise PrivateDeliveryHeld("private delivery evidence held") from None


@dataclass(frozen=True)
class _ReceiptScope:
    """Shared private receipt fields. No authority is established here."""

    run_id: int
    attempt: int
    head_sha: str
    artifact_sha256: str = field(repr=False)
    grant_id: str
    expires_at: str
    max_employer_requests: int
    client_id: str = field(repr=False)
    profile_id: str = field(repr=False)
    destination_id: str = field(repr=False)
    destination_sha256: str = field(repr=False)
    spreadsheet_id: str = field(repr=False)
    sheet_id: int
    brief_sha256: str
    provider: str
    board: str = field(repr=False)
    company: str = field(repr=False)
    allow_compact_prepare: bool = False
    managed_revision: int | None = None
    managed_brief_sha256: str | None = None


@dataclass(frozen=True)
class PrivateDeliveryFixtureScope(_ReceiptScope):
    """Fixture-only expected scope. Never accepted for managed preparation."""


def _receipt_scope_sha256(scope):
    return hashlib.sha256(json.dumps(asdict(scope), sort_keys=True, separators=(",", ":")).encode()).hexdigest()


fixture_scope_sha256 = _receipt_scope_sha256


def _clean_transport(client):
    return (type(client) is httpx.Client and type(client._transport) is httpx.MockTransport
            and not client.trust_env and client.auth is None and not client.follow_redirects
            and not client.cookies and not client.params and not any(client.event_hooks.values())
            and not any(client._mounts.values())
            and not any(name in client.headers for name in ("authorization", "proxy-authorization", "cookie")))


def _parse_utc(value):
    if type(value) is not str:
        _hold()
    # Preserve the existing explicit UTC text normalization for receipt validation.
    at = datetime.fromisoformat(value.replace("Z", "+00:00"))  # noqa: FURB162
    if at.tzinfo is not UTC:
        _hold()
    return at


def _receipt_scope_check(scope, expected_scope_sha256, envelope, brief, now):
    """Check the exact private receipt binding, after caller transport admission."""
    if (now.tzinfo is not UTC
            or type(expected_scope_sha256) is not str
            or expected_scope_sha256 != _receipt_scope_sha256(scope)
            or type(envelope) is not bytes
            or not re.fullmatch(r"[0-9a-f]{64}", scope.artifact_sha256)
            or hashlib.sha256(envelope).hexdigest() != scope.artifact_sha256
            or scope.attempt != 1 or scope.max_employer_requests not in (2, 3)
            or scope.client_id != brief.client_id
            or scope.brief_sha256 != _stable_brief_fingerprint(brief)
            or scope.profile_id != delivery_profile_control_id(scope.client_id, scope.destination_id)
            or scope.provider not in {"lever", "smartrecruiters"}):
        _hold()
    expiry = _parse_utc(scope.expires_at)
    if not now < expiry <= now + timedelta(hours=1):
        _hold()
    return expiry


def _scope_check(scope, expected_scope_sha256, envelope, repository, client, brief, now):
    # Keep the original fixture boundary independent of common receipt checks.
    if (type(scope) is not PrivateDeliveryFixtureScope
            or type(repository) is not SQLiteRepository or repository.remote_url
            or not _clean_transport(client)):
        _hold()
    return _receipt_scope_check(scope,expected_scope_sha256,envelope,brief,now)


def _receipt_check(evidence, scope, brief, now):
    job = evidence.job
    if (
        evidence.source != "headcountlabs" or evidence.region != "us"
        or evidence.client_id != scope.client_id or evidence.brief_sha256 != scope.brief_sha256
        or evidence.matcher_version != MATCHER_VERSION
        or (evidence.decision == "possible_match" and (
            not scope.allow_compact_prepare or not blank_optional_preferences(brief)
        ))
        or evidence.requires_employer_recheck is not True
        or job.source != scope.provider or job.source_board_id != scope.board or job.company != scope.company
        or job.remote_status != "remote" or "United States" not in job.eligible_countries
        or not 1 <= evidence.form_requests <= 2
        or not re.fullmatch(r"[0-9a-f]{64}", evidence.form_body_sha256)
    ):
        _hold()
    posted, detail, form, matched = (_parse_utc(value) for value in (
        job.posted_at, evidence.detail_observed_at, evidence.form_observed_at, evidence.match_evaluated_at,
    ))
    if not posted <= detail <= form <= now or not detail <= matched <= form:
        _hold()
    if now - posted > timedelta(hours=72) or now - form > timedelta(hours=6):
        _hold()


def _profile(repository, scope):
    profile = ClientDeliveryProfileStore(repository).get(scope.client_id, scope.destination_id)
    destination = ClientSheetDestinationStore(repository).get(scope.client_id, scope.destination_id)
    if (
        profile.status != "active" or profile.delivery_mode != "review"
        or destination.status != "ready" or destination.purpose != "verified"
        or destination.config_sha256 != scope.destination_sha256
        or destination.spreadsheet_id != scope.spreadsheet_id or destination.sheet_id != scope.sheet_id
    ):
        _hold()
    if scope.allow_compact_prepare:
        from job_scout.operator_clients import OperatorClientStore
        managed = OperatorClientStore(repository).get_for_profile(scope.client_id, scope.destination_id)
        if (managed is None or type(scope.managed_revision) is not int
                or managed.brief_revision != scope.managed_revision
                or managed.brief_sha256 != scope.managed_brief_sha256
                or _stable_brief_fingerprint(managed.brief) != scope.brief_sha256):
            _hold()
    return profile, destination


def _stage_compact_prepared_receipt(*, repository, job, match, brief, scope, expiry, form, now,
                           detail_observed_at, form_observed_at, source_record_id):
    """One authenticated recheck, existing inventory/match/prepare only."""
    from job_scout.compact_core_proof import (
        MARKER,
        CoreCompactPublicationProof,
        compact_observation,
        compact_payload_digest,
        match_digest,
    )
    from job_scout.domain.daily_batch import DailyBatchRequest
    from job_scout.operator_clients import provisioning_payload_sha256
    from job_scout.orchestration.daily_batch import prepare_daily_batch
    from job_scout.storage.daily_batches import DailyBatchStore

    # Existing writer transaction; never alter an existing full-body or historical
    # identity via this one-job fixture. Known aliases still merge normally.
    verified = form_observed_at
    expires = min(expiry, verified + timedelta(hours=6), job.posted_at + timedelta(hours=72))
    if not job.posted_at <= detail_observed_at <= match.evaluated_at <= verified < expires or verified < now:
        _hold()
    store = DailyBatchStore(repository)
    with repository.connect() as c:
        c.execute("BEGIN IMMEDIATE")
        managed = c.execute(
            "SELECT sourcing_plan_id,brief_revision,brief_sha256,search_brief_json "
            "FROM operator_clients WHERE client_id=? AND destination_id=?",
            (scope.client_id, scope.destination_id),
        ).fetchone()
        if (managed is None or managed["brief_revision"] != scope.managed_revision
                or managed["brief_sha256"] != scope.managed_brief_sha256):
            _hold()
        from job_scout.domain.models import SearchBrief
        stored = SearchBrief.model_validate_json(managed["search_brief_json"])
        if (_stable_brief_fingerprint(stored) != _stable_brief_fingerprint(brief)
                or provisioning_payload_sha256(json.loads(managed["search_brief_json"])) != managed["brief_sha256"]):
            _hold()
        match_scope = managed["sourcing_plan_id"] + ":" + scope.grant_id
        compact = compact_observation(job, match_scope)
        compact.raw_metadata[MARKER].update(artifact_sha256=scope.artifact_sha256, source_record_id=source_record_id,
                                            attribution=HEADCOUNTLABS_ATTRIBUTION)
        proof = CoreCompactPublicationProof(
            source=job.source, job_id=job.id, board=job.source_board_id, provider_posting_id=job.source_job_id,
            canonical_url=str(job.canonical_url), application_url=str(job.apply_url), observed_form_url=form.form_url,
            form_sha256=form.body_sha256, form_requests=form.requests, artifact_sha256=scope.artifact_sha256,
            source_record_id=source_record_id, published_at=job.posted_at, detail_observed_at=detail_observed_at,
            verified_at=verified, expires_at=expires, client_id=scope.client_id, managed_revision=managed["brief_revision"],
            match_scope_id=match_scope, brief_sha256=managed["brief_sha256"],
            destination_sha256=scope.destination_sha256, match_sha256=match_digest(match),
            compact_sha256="0"*64,
            mandatory_only_verified="mandatory_only_verified" if mandatory_only_match(stored, match) else None,
        )
        compact.raw_metadata[MARKER]["provenance_sha256"] = proof.provenance_sha256()
        proof = CoreCompactPublicationProof.model_validate({
            **proof.model_dump(), "compact_sha256": compact_payload_digest(compact),
        })
        # Verify the actual managed binding under the same write lock prior to
        # persistence. Preparation and final append re-read it independently.
        request = DailyBatchRequest(
            client_id=scope.client_id, destination="client-sheet://" + scope.destination_id,
            destination_id=scope.destination_id, destination_config_sha256=scope.destination_sha256,
            idempotency_key="compact-" + scope.grant_id, requested_quota=1,
            evidence_scope_id=match_scope, evaluation_id=scope.grant_id, candidate_job_ids=(job.id,),
            evidence_sha256="0"*64, match_scope_id=match_scope,
            brief_revision_id=f"operator-r{managed['brief_revision']}", brief_sha256=managed["brief_sha256"],
            completeness="partial", freshness_evaluated_at=verified, observation_expires_at=expires,
            max_posting_age_hours=72, unknown_posting_age_policy="reject", employer_publication_proofs=(proof,),
        )
        store._verify_managed_publication_scope(c, request)
        if c.execute("SELECT 1 FROM jobs WHERE id=? OR (source=? AND source_board_id=? AND source_job_id=?)",
                     (job.id, job.source, job.source_board_id, job.source_job_id)).fetchone():
            _hold()
        repository._upsert_jobs_in_connection(c, (compact,), verified.isoformat())
        c.execute("INSERT INTO scoped_job_matches VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                  repository._scoped_match_row(match, match_scope))
    request = request.model_copy(update={"evidence_sha256": store.evidence_digest(
        scope.client_id, (job.id,), match_scope_id=match_scope,
    )})
    return prepare_daily_batch(repository=repository, request=request)


# Retain the existing disposable native test seam. It is not a live issuer.
_stage_compact_fixture = _stage_compact_prepared_receipt


def recheck_private_delivery_fixture(*, repository, client, brief, scope, expected_scope_sha256,
                                     envelope, recipient_key, now, prepare_compact=False):
    """Recheck one posting; default hold, explicit local compact preparation only."""
    try:
        if type(prepare_compact) is not bool or type(scope) is not PrivateDeliveryFixtureScope or prepare_compact is not scope.allow_compact_prepare:
            _hold()
        return _recheck_admitted_receipt(repository=repository,client=client,brief=brief,scope=scope,
            expected_scope_sha256=expected_scope_sha256,envelope=envelope,recipient_key=recipient_key,
            now=now,prepare_compact=prepare_compact)
    except Exception:  # noqa: BLE001 - private artifact/provider/client details never leak
        _hold()


def _recheck_admitted_receipt(*, repository, client, brief, scope, expected_scope_sha256,
                              envelope, recipient_key, now, prepare_compact):
    """The existing exact receipt path, still independently fixture-gated.

    The managed entry point has separate typed admission. This fixture
    cannot borrow an arbitrary transport predicate or caller expiry.
    """
    if type(prepare_compact) is not bool or type(scope) is not PrivateDeliveryFixtureScope or prepare_compact is not scope.allow_compact_prepare:
        _hold()
    expiry = _scope_check(scope,expected_scope_sha256,envelope,repository,client,brief,now)
    from job_scout.private_delivery_evidence import open_private_delivery_evidence

    evidence = open_private_delivery_evidence(recipient_key, envelope, run_id=scope.run_id,
                                              attempt=scope.attempt, head_sha=scope.head_sha)
    _receipt_check(evidence, scope, brief, now)
    _, _destination = _profile(repository, scope)
    if not SourceDiscoveryStore(repository).claim_publication_grant(
        grant_id=scope.grant_id, policy_sha256=expected_scope_sha256, expires_at=expiry,
        max_requests=scope.max_employer_requests, now=now,
    ):
        _hold()
    job, match, detail_observed_at = _recheck_detail(client, scope, brief, evidence, now)
    if not _clean_transport(client):
        _hold()
    form, form_observed_at = _recheck_form(client, scope, evidence, job)
    if not _clean_transport(client):
        _hold()
    _profile(repository, scope)
    if prepare_compact is True:
        return _stage_compact_prepared_receipt(repository=repository, job=job, match=match, brief=brief,
                                      scope=scope, expiry=expiry, form=form, now=now,
                                      detail_observed_at=detail_observed_at, form_observed_at=form_observed_at,
                                      source_record_id=evidence.source_record_id)
    # Default recheck-only approval never writes inventory or prepares a batch.
    return "verified_recheck_storage_held"


def _recheck_detail(client, scope, brief, evidence, now):
    """Match the exact fresh employer response, never reconstruct a job from the projection."""
    projected = evidence.job
    if scope.provider == "lever":
        instance, separator, board = scope.board.partition(":")
        if not separator or instance not in {"global", "eu"} or not board:
            _hold()
        coordinates = {"instance": instance, "site": board}
    else:
        coordinates = {"board": scope.board}
    request = ExactPostingRequest({"source": scope.provider, "coordinates": coordinates},
                                  scope.company, projected.source_job_id, None)
    origin = DiscoveryOrigin("headcountlabs", evidence.source_record_id,
                             {"attribution": HEADCOUNTLABS_ATTRIBUTION})
    observed = observe_exact_core_posting(request, origin=origin, client=client, now=now)
    detail_observed_at = datetime.now(UTC)
    job = observed.job
    if (job is None or observed.status != "verified" or observed.employer_requests != 1
            or observed.freshness_status != "fresh_72h"
            or job.description_text is None
            or (job.id, job.source, job.source_board_id, job.source_job_id, str(job.canonical_url),
                str(job.apply_url), job.content_fingerprint, job.company)
            != (projected.id, projected.source, projected.source_board_id, projected.source_job_id,
                projected.canonical_url, projected.apply_url, projected.content_fingerprint, projected.company)
            or job.posted_at != _parse_utc(projected.posted_at)
            or "United States" not in job.eligible_countries or job.remote_status.value != "remote"):
        _hold()
    match = match_job(job, brief)
    if (match.decision.value != evidence.decision or match.matcher_version != evidence.matcher_version
            or (match.decision.value != "strong_match" and not mandatory_only_match(brief, match))):
        _hold()
    return job, match, detail_observed_at


def _recheck_form(client, scope, evidence, job):
    form = probe_application(job, client, remaining_requests=scope.max_employer_requests - 1,
                             retain_observed_form_url=True)
    form_observed_at = datetime.now(UTC)
    if (form.status != "visible_application_controls"
            or form.form_url != evidence.form_url or not _exact(job, form.form_url)
            or not form.body_sha256 or not re.fullmatch(r"[0-9a-f]{64}", form.body_sha256)
            or not 1 <= form.requests <= scope.max_employer_requests - 1):
        _hold()
    return form, form_observed_at
