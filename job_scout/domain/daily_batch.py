"""Daily Batch V1: explicit evidence inputs and unit-bearing immutable results."""

from __future__ import annotations

from bisect import bisect_left
from datetime import datetime
from typing import Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_serializer,
    model_validator,
)

from job_scout.compact_core_proof import CoreCompactPublicationProof
from job_scout.domain.models import UnknownEligibilityPolicy
from job_scout.posting_freshness import (
    MANDATORY_EMPLOYER_PUBLICATION_PROVIDERS,
    AshbyPublicationProof,
    EmployerPublicationProof,
    OriginalPublicationProof,
)


class BatchConflict(ValueError):
    """A key, evidence scope, or destination cannot safely be reused."""


class RetryableDestinationConflict(BatchConflict):
    """Destination state must be corrected or reconciled before retrying."""


class BatchModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class DailyBatchRequest(BatchModel):
    client_id: str
    destination: str
    destination_id: str | None = None
    destination_config_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    idempotency_key: str
    requested_quota: int = Field(strict=True, ge=1)
    include_needs_review: bool = False
    max_jobs_per_employer_per_batch: int | None = Field(default=None, ge=1, le=1000)
    employer_cooldown_days: int = Field(default=0, ge=0, le=3650)
    max_posting_age_hours: int | None = Field(default=None, ge=1, le=24 * 30)
    unknown_posting_age_policy: UnknownEligibilityPolicy = UnknownEligibilityPolicy.REVIEW
    freshness_evaluated_at: datetime | None = None
    observation_expires_at: datetime | None = None
    evidence_scope_id: str
    evaluation_id: str
    candidate_job_ids: tuple[str, ...]
    evidence_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    match_scope_id: str | None = None
    # Legacy job_matches have no immutable revision association. Null is honest.
    brief_revision_id: str | None = None
    brief_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    completeness: Literal["complete", "partial", "unknown"] = "unknown"
    source_failures: tuple[str, ...] = ()
    # None is legacy/off. An explicit empty tuple holds all unproved candidates.
    original_publication_proofs: tuple[OriginalPublicationProof, ...] | None = None
    # Separate authority, scope and wire field: latest employer publication is
    # not original publication and must not impose a new rule on other ATSs.
    ashby_publication_proofs: tuple[AshbyPublicationProof, ...] | None = None
    employer_publication_proofs: tuple[EmployerPublicationProof, ...] | None = None
    # Explicit automatic-profile proof preparation authority; omission preserves
    # historical review-only receipt serialization.
    managed_proof_delivery_mode: Literal["auto"] | None = None
    # Exact static file-profile preparation; old managed/ordinary receipts
    # cannot be treated as a protected automatic static append.
    static_auto_prepared: Literal["static-auto-v1"] | None = None

    @model_serializer(mode="wrap")
    def preserve_legacy_serialization(self, handler):
        serialized = handler(self)
        if self.original_publication_proofs is None:
            serialized.pop("original_publication_proofs", None)
        if self.ashby_publication_proofs is None:
            serialized.pop("ashby_publication_proofs", None)
        if self.employer_publication_proofs is None:
            serialized.pop("employer_publication_proofs", None)
        if self.managed_proof_delivery_mode is None:
            serialized.pop("managed_proof_delivery_mode", None)
        if self.static_auto_prepared is None:
            serialized.pop("static_auto_prepared", None)
        return serialized

    @field_validator("original_publication_proofs", "ashby_publication_proofs", "employer_publication_proofs")
    @classmethod
    def canonical_proofs(cls, values):
        if values is None:
            return None
        if len({proof.job_id for proof in values}) != len(values):
            raise ValueError("original publication requires one proof per job")
        return tuple(sorted(values, key=lambda proof: proof.job_id))

    def original_publication_proof_for(self, job_id: str) -> OriginalPublicationProof | None:
        proofs = self.original_publication_proofs or ()
        index = bisect_left(proofs, job_id, key=lambda proof: proof.job_id)
        return proofs[index] if index < len(proofs) and proofs[index].job_id == job_id else None

    @property
    def uses_bound_publication_proof(self) -> bool:
        return any(proofs is not None for proofs in (
            self.original_publication_proofs, self.ashby_publication_proofs, self.employer_publication_proofs,
        ))

    def requires_publication_proof(self, source: str) -> bool:
        return source in MANDATORY_EMPLOYER_PUBLICATION_PROVIDERS or any(
            proof.source == source for proof in self.employer_publication_proofs or ()
        ) or self.original_publication_proofs is not None or (
            source == "ashby" and self.ashby_publication_proofs is not None
        )

    def requires_strong_posting_proof(self, source: str) -> bool:
        return source in MANDATORY_EMPLOYER_PUBLICATION_PROVIDERS or any(
            proof.source == source for proof in self.employer_publication_proofs or ()
        ) or (
            source == "ashby" and self.ashby_publication_proofs is not None
        )

    def publication_proof_for(self, job_id: str, source: str) -> OriginalPublicationProof | AshbyPublicationProof | EmployerPublicationProof | None:
        employer_proof = next((proof for proof in self.employer_publication_proofs or ()
                               if proof.source == source and proof.job_id == job_id), None)
        if source in MANDATORY_EMPLOYER_PUBLICATION_PROVIDERS or employer_proof is not None:
            return employer_proof
        if source == "ashby" and self.ashby_publication_proofs is not None:
            proofs = self.ashby_publication_proofs
            index = bisect_left(proofs, job_id, key=lambda proof: proof.job_id)
            return proofs[index] if index < len(proofs) and proofs[index].job_id == job_id else None
        return self.original_publication_proof_for(job_id)

    @field_validator(
        "client_id", "destination", "idempotency_key", "evidence_scope_id", "evaluation_id"
    )
    @classmethod
    def non_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("explicit nonblank identity required")
        return value.strip()

    @field_validator("match_scope_id")
    @classmethod
    def nonblank_match_scope(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if not value:
            raise ValueError("match_scope_id must not be blank")
        return value

    @field_validator("candidate_job_ids")
    @classmethod
    def canonical_candidates(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        if any(not value.strip() for value in values) or len(set(values)) != len(values):
            raise ValueError("candidate IDs must be nonblank and unique")
        return tuple(sorted(values))

    @model_validator(mode="after")
    def revision_attribution(self) -> DailyBatchRequest:
        if (self.brief_revision_id is None) != (self.brief_sha256 is None):
            raise ValueError("revision attribution requires both revision ID and artifact hash")
        if self.brief_revision_id is not None and not self.brief_revision_id.strip():
            raise ValueError("revision ID must not be blank")
        if self.max_posting_age_hours is not None and self.freshness_evaluated_at is None:
            raise ValueError("posting freshness requires an explicit evaluation timestamp")
        if self.original_publication_proofs is not None and (
            self.freshness_evaluated_at is None
            or self.freshness_evaluated_at.utcoffset() is None
            or not {proof.job_id for proof in self.original_publication_proofs}
            <= set(self.candidate_job_ids)
        ):
            raise ValueError("original publication proof requires evaluated candidate scope")
        if self.ashby_publication_proofs is not None and (
            self.freshness_evaluated_at is None
            or self.freshness_evaluated_at.utcoffset() is None
            or not {proof.job_id for proof in self.ashby_publication_proofs} <= set(self.candidate_job_ids)
        ):
            raise ValueError("Ashby publication proof requires strict evaluated candidate scope")
        if self.employer_publication_proofs is not None and (
            self.freshness_evaluated_at is None
            or self.freshness_evaluated_at.utcoffset() is None
            or not {proof.job_id for proof in self.employer_publication_proofs} <= set(self.candidate_job_ids)
        ):
            raise ValueError("employer publication proof requires strict evaluated candidate scope")
        compact = [p for p in self.employer_publication_proofs or () if isinstance(p, CoreCompactPublicationProof)]
        if compact and (len(compact) != 1 or len(self.employer_publication_proofs) != 1
                or self.candidate_job_ids != (compact[0].job_id,) or self.requested_quota != 1
                or self.include_needs_review or self.managed_proof_delivery_mode is not None
                or not self.destination.startswith("client-sheet://")
                or not (self.brief_revision_id or "").startswith("operator-r")
                or self.evidence_scope_id != compact[0].match_scope_id
                or self.match_scope_id != compact[0].match_scope_id
                or self.client_id != compact[0].client_id or self.brief_sha256 != compact[0].brief_sha256
                or self.destination_config_sha256 != compact[0].destination_sha256
                or self.observation_expires_at != compact[0].expires_at):
            raise ValueError("compact observation requires exact managed scope")
        if self.managed_proof_delivery_mode is not None and (
            self.include_needs_review or not self.destination.startswith("client-sheet://")
            or not self.destination_id or not self.destination_config_sha256
            or not (self.brief_revision_id or "").startswith("operator-r")
            or self.ashby_publication_proofs is None and self.employer_publication_proofs is None
            or set(self.candidate_job_ids) != {
                proof.job_id for proof in (*(self.ashby_publication_proofs or ()), *(self.employer_publication_proofs or ()))
            }
        ):
            raise ValueError("automatic managed publication requires exact verified-only proof scope")
        if self.static_auto_prepared is not None and (
            (self.client_id, self.destination_id, self.destination) !=
            ("nicocipher", "primary-jobs", "client-sheet://primary-jobs")
            or self.include_needs_review or self.requested_quota != 1
            or self.managed_proof_delivery_mode is not None or compact
            or self.original_publication_proofs is not None
            or not self.destination_config_sha256 or not self.brief_revision_id
            or self.brief_revision_id.startswith("operator-r")
            or not self.brief_sha256 or self.match_scope_id != self.brief_sha256
            or len(self.candidate_job_ids) != 1
            or tuple(proof.job_id for proof in (
                *(self.ashby_publication_proofs or ()), *(self.employer_publication_proofs or ()),
            )) != self.candidate_job_ids
        ):
            raise ValueError("static automatic preparation requires exact native file scope")
        if self.observation_expires_at is not None and (
            self.observation_expires_at.utcoffset() is None
            or self.completeness != "partial"
            or self.destination_id is None
        ):
            raise ValueError("scoped observations require a UTC-aware partial client batch")
        if (self.destination_id is None) != (self.destination_config_sha256 is None):
            raise ValueError(
                "client destination attribution requires both destination ID and config hash"
            )
        if self.destination_id is not None and not self.destination_id.strip():
            raise ValueError("destination ID must not be blank")
        return self


class DailyBatchCounts(BatchModel):
    candidate_postings: int = Field(ge=0)
    match_eligible_postings: int = Field(ge=0)
    needs_review_postings: int = Field(ge=0)
    rejected_postings: int = Field(ge=0)
    selection_eligible_postings: int = Field(default=0, ge=0)
    match_eligible_groups: int = Field(ge=0)
    selection_eligible_groups: int = Field(default=0, ge=0)
    historically_suppressed_groups: int = Field(ge=0)
    previously_delivered_groups: int = Field(ge=0)
    duplicate_postings_collapsed: int = Field(ge=0)
    fresh_eligible_groups: int = Field(ge=0)
    fresh_eligible_employers: int = Field(default=0, ge=0)
    employer_cooldown_suppressed_groups: int = Field(default=0, ge=0)
    stale_posting_suppressed_groups: int = Field(default=0, ge=0)
    unknown_age_suppressed_groups: int = Field(default=0, ge=0)
    invalid_time_suppressed_groups: int = Field(default=0, ge=0)
    provider_paused_suppressed_groups: int = Field(default=0, ge=0)
    closed_posting_suppressed_groups: int = Field(default=0, ge=0)
    company_cap_suppressed_groups: int = Field(default=0, ge=0)
    selected_groups: int = Field(ge=0)

    @model_validator(mode="after")
    def accounting(self) -> DailyBatchCounts:
        if self.candidate_postings != (
            self.match_eligible_postings + self.needs_review_postings + self.rejected_postings
        ):
            raise ValueError("posting decisions must partition candidate postings")
        selection_postings = (
            self.selection_eligible_postings or self.match_eligible_postings
        )
        selection_groups = self.selection_eligible_groups or self.match_eligible_groups
        if not (
            self.match_eligible_postings
            <= selection_postings
            <= self.match_eligible_postings + self.needs_review_postings
        ):
            raise ValueError("selection eligibility must be a subset of reviewable supply")
        if selection_postings != (
            selection_groups + self.duplicate_postings_collapsed
        ):
            raise ValueError("duplicate accounting must retain posting/group units")
        if (
            selection_groups
            != (
                self.historically_suppressed_groups
                + self.previously_delivered_groups
                + self.fresh_eligible_groups
            )
            or self.selected_groups > self.fresh_eligible_groups
            or (
                self.employer_cooldown_suppressed_groups
                + self.stale_posting_suppressed_groups
                + self.unknown_age_suppressed_groups
                + self.invalid_time_suppressed_groups
                + self.provider_paused_suppressed_groups
                + self.closed_posting_suppressed_groups
                + self.company_cap_suppressed_groups
                > self.fresh_eligible_groups
            )
        ):
            raise ValueError("group suppression/selection accounting does not balance")
        return self


class DailyBatchItem(BatchModel):
    ordinal: int = Field(ge=1)
    delivery_group_id: str
    representative_job_id: str
    evidence_sha256: str
    matcher_version: str


class DailyBatchResult(BatchModel):
    batch_id: str
    generation_id: str | None = None
    request: DailyBatchRequest
    status: Literal["prepared", "failed", "delivered"]
    assembled_at: datetime
    delivered_at: datetime | None = None
    counts: DailyBatchCounts
    selected_count: int = Field(ge=0)
    shortfall: int = Field(ge=0)
    items: tuple[DailyBatchItem, ...]
    dedupe_version: str
    error: str | None = None

    @model_validator(mode="after")
    def quota_invariants(self) -> DailyBatchResult:
        if not (
            self.selected_count == self.counts.selected_groups == len(self.items)
            and self.selected_count <= self.request.requested_quota
            and self.shortfall == self.request.requested_quota - self.selected_count
            and [i.ordinal for i in self.items] == list(range(1, self.selected_count + 1))
            and len({i.delivery_group_id for i in self.items}) == self.selected_count
        ):
            raise ValueError("invalid batch quota, shortfall, ordering or group uniqueness")
        return self
