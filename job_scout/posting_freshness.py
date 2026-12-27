"""Shared posting-age eligibility semantics for delivery and benchmarks."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_serializer, model_validator

from job_scout.compact_core_proof import CoreCompactPublicationProof, requires_compact_proof
from job_scout.domain.models import Job, UnknownEligibilityPolicy


def posting_freshness_disposition(
    *,
    posted_at: datetime | None,
    max_age_hours: int | None,
    unknown_policy: UnknownEligibilityPolicy,
    evaluated_at: datetime | None,
) -> str | None:
    """Return the production suppression reason, or None when age is eligible."""
    if max_age_hours is None:
        return None
    if posted_at is None:
        return None if unknown_policy is UnknownEligibilityPolicy.ALLOW else "posting_age_unknown"
    if evaluated_at is None:
        raise ValueError("posting freshness requires an explicit evaluation timestamp")

    evaluated = evaluated_at.replace(tzinfo=evaluated_at.tzinfo or UTC).astimezone(UTC)
    posted = posted_at.replace(tzinfo=posted_at.tzinfo or UTC).astimezone(UTC)
    age_seconds = (evaluated - posted).total_seconds()
    if age_seconds < -300:
        return "posting_time_invalid"
    if age_seconds > max_age_hours * 3600:
        return "stale_posting"
    return None


class OriginalPublicationProof(BaseModel):
    """Caller-verified first-publication evidence for one exact posting version."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    job_id: str = Field(min_length=1)
    source: str = Field(min_length=1)
    board: str = Field(min_length=1)
    provider_posting_id: str = Field(min_length=1)
    canonical_url: str = Field(min_length=1)
    content_fingerprint: str = Field(min_length=1)
    authority: Literal["greenhouse_direct_first_published", "employer_verified_first_publication"]
    evidence_ref: str = Field(min_length=1, max_length=1024)
    original_at: AwareDatetime
    verified_at: AwareDatetime
    # Optional on the wire so historical receipts still deserialize. It is
    # required for a new positive match against SmartRecruiters.
    provider_posting_uuid: UUID | None = None

    @model_serializer(mode="wrap")
    def preserve_legacy_serialization(self, handler):
        serialized = handler(self)
        if self.provider_posting_uuid is None:
            serialized.pop("provider_posting_uuid", None)
        return serialized

    @model_validator(mode="after")
    def valid_authority_and_order(self) -> OriginalPublicationProof:
        if self.original_at > self.verified_at:
            raise ValueError("verification cannot predate original publication")
        if self.authority == "greenhouse_direct_first_published" and self.source != "greenhouse":
            raise ValueError("Greenhouse direct field cannot prove another provider's posting")
        if self.provider_posting_uuid is not None and (
            self.source != "smartrecruiters" or self.provider_posting_uuid.int == 0
        ):
            raise ValueError("posting UUID requires a non-nil SmartRecruiters posting identity")
        return self

    @property
    def publication_at(self) -> datetime:
        return self.original_at

    def matches(self, job: Job) -> bool:
        identity_matches = (
            self.job_id,
            self.source,
            self.board,
            self.provider_posting_id,
            self.canonical_url,
            self.content_fingerprint,
        ) == (
            job.id,
            job.source,
            job.source_board_id,
            job.source_job_id,
            str(job.canonical_url),
            job.content_fingerprint,
        )
        if not identity_matches or self.source != "smartrecruiters":
            return identity_matches

        current_uuid = job.raw_metadata.get("posting_uuid")
        if self.provider_posting_uuid is None or type(current_uuid) is not str:
            return False
        # A canonical match binds caller-verified proof to the current
        # provider observation; it does not create first-publication proof.
        return current_uuid.casefold() == str(self.provider_posting_uuid)


class AshbyPublicationProof(BaseModel):
    """Explicitly opted-in employer publication event, never first-ever proof.

    The form hash is provenance of exact candidate controls observed via GET,
    not evidence of a successfully submitted application.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)
    job_id: str = Field(min_length=1)
    source: Literal["ashby"] = "ashby"
    board: str = Field(min_length=1)
    provider_posting_id: str = Field(min_length=1)
    canonical_url: str = Field(min_length=1)
    content_fingerprint: str = Field(min_length=1)
    authority: Literal["ashby_employer_published_at"] = "ashby_employer_published_at"
    published_at: AwareDatetime
    verified_at: AwareDatetime
    application_url: str = Field(min_length=1)
    observed_form_url: str = Field(min_length=1)
    application_evidence: Literal["visible_application_controls"] = "visible_application_controls"
    form_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def publication_order(self) -> AshbyPublicationProof:
        if self.published_at > self.verified_at:
            raise ValueError("verification cannot predate employer publication")
        return self

    @property
    def publication_at(self) -> datetime:
        return self.published_at

    def matches(self, job: Job) -> bool:
        from job_scout.application_proof import _exact

        try:
            advertised = datetime.fromisoformat(job.raw_metadata["publishedAt"])
        except (KeyError, TypeError, ValueError):
            return False
        return (
            (self.job_id, self.source, self.board, self.provider_posting_id,
             self.canonical_url, self.content_fingerprint, self.application_url)
            == (job.id, job.source, job.source_board_id, job.source_job_id,
                str(job.canonical_url), job.content_fingerprint, str(job.apply_url))
            and job.apply_url is not None
            and job.raw_metadata.get("isListed") is True
            and job.remote_status.value == "remote"
            and advertised.utcoffset() is not None
            and advertised == job.posted_at == self.published_at
            and self.canonical_url == f"https://jobs.ashbyhq.com/{self.board}/{self.provider_posting_id}"
            and _exact(job, self.application_url) and _exact(job, self.observed_form_url)
        )


class GemPublicationProof(BaseModel):
    """Exact employer post publication plus observed same-post application controls.

    Per-post first publication is not first-ever parent requisition age.
    Parent aliases and prior publication conflicts are checked separately under lock.
    """
    model_config = ConfigDict(extra="forbid", frozen=True)
    job_id: str = Field(min_length=1)
    source: Literal["gem"] = "gem"
    board: str = Field(min_length=1)
    provider_posting_id: str = Field(min_length=1)
    internal_job_id: str = Field(min_length=1, max_length=200)
    requisition_id: str = Field(min_length=1, max_length=200)
    canonical_url: str = Field(min_length=1)
    content_fingerprint: str = Field(min_length=1)
    authority: Literal["gem_employer_first_post_published_at"] = "gem_employer_first_post_published_at"
    published_at: AwareDatetime
    verified_at: AwareDatetime
    application_url: str = Field(min_length=1)
    observed_form_url: str = Field(min_length=1)
    application_evidence: Literal["visible_application_controls"] = "visible_application_controls"
    form_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def publication_order(self):
        if self.published_at > self.verified_at:
            raise ValueError("verification cannot predate employer publication")
        return self

    @property
    def publication_at(self) -> datetime:
        return self.published_at

    def matches(self, job: Job) -> bool:
        from job_scout.application_proof import _exact
        from job_scout.gem_identity import _identity, _us_remote_label

        raw = job.raw_metadata
        try:
            advertised = datetime.fromisoformat(raw["first_published_at"])
            created = datetime.fromisoformat(raw["created_at"])
            updated = datetime.fromisoformat(raw["updated_at"])
        except (KeyError, TypeError, ValueError):
            return False
        return (
            (self.job_id, self.source, self.board, self.provider_posting_id,
             self.canonical_url, self.content_fingerprint, self.application_url)
            == (job.id, job.source, job.source_board_id, job.source_job_id,
                str(job.canonical_url), job.content_fingerprint, str(job.apply_url))
            and job.apply_url is not None
            and _identity(raw, self.board) == (
                self.provider_posting_id, self.internal_job_id, self.requisition_id,
            )
            and _us_remote_label(raw) is not None and job.remote_status.value == "remote"
            and all(stamp.utcoffset() is not None for stamp in (created, advertised, updated))
            and advertised == job.posted_at == self.published_at
            and created <= advertised <= updated <= self.verified_at
            and _exact(job, self.application_url) and _exact(job, self.observed_form_url)
        )


class WorkablePublicationProof(BaseModel):
    """Exact employer widget/detail publication day + precise timestamp + form."""
    model_config = ConfigDict(extra="forbid", frozen=True)
    job_id: str = Field(min_length=1)
    source: Literal["workable"] = "workable"
    board: str = Field(min_length=1)
    provider_posting_id: str = Field(min_length=1)
    canonical_url: str = Field(min_length=1)
    content_fingerprint: str = Field(min_length=1)
    authority: Literal["workable_corroborated_employer_published_at"] = "workable_corroborated_employer_published_at"
    published_at: AwareDatetime
    verified_at: AwareDatetime
    application_url: str = Field(min_length=1)
    observed_form_url: str = Field(min_length=1)
    application_evidence: Literal["visible_application_controls"] = "visible_application_controls"
    form_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    widget_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    detail_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    vacancy_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def publication_order(self):
        if self.published_at > self.verified_at:
            raise ValueError("verification cannot predate employer publication")
        return self

    @property
    def publication_at(self):
        return self.published_at

    def matches(self, job: Job) -> bool:
        from job_scout.application_proof import _exact
        from job_scout.production_registry import WORKABLE_ALLOWED_BOARDS
        from job_scout.workable_identity import workable_canonical_url

        raw = job.raw_metadata
        try:
            advertised = datetime.fromisoformat(raw["published"])
        except (KeyError, TypeError, ValueError):
            return False
        return (
            (self.job_id, self.source, self.board, self.provider_posting_id,
             self.canonical_url, self.content_fingerprint, self.application_url)
            == (job.id, job.source, job.source_board_id, job.source_job_id,
                str(job.canonical_url), job.content_fingerprint, str(job.apply_url))
            and job.apply_url is not None
            and self.board in WORKABLE_ALLOWED_BOARDS
            and workable_canonical_url(self.application_url) == self.canonical_url
            and _exact(job, self.application_url) and _exact(job, self.observed_form_url)
            and raw.get("employer_publication_required") is True
            and raw.get("detail_verified") is True and raw.get("accepting_application_verified") is True
            and raw.get("date_precision") == "instant" and job.remote_status.value == "remote"
            and raw.get("board") == self.board and raw.get("code") == self.provider_posting_id
            and advertised.utcoffset() is not None and advertised == job.posted_at == self.published_at
            and raw.get("created_at") == raw.get("published_on") == advertised.astimezone(UTC).date().isoformat()
            and (raw.get("widget_sha256"), raw.get("detail_sha256"), raw.get("vacancy_sha256"))
            == (self.widget_sha256, self.detail_sha256, self.vacancy_sha256)
            and raw.get("form_sha256") == self.form_sha256
        )


def requires_workable_employer_proof(job: Job) -> bool:
    return job.source == "workable" and job.raw_metadata.get("employer_publication_required") is True


def requires_ashby_employer_proof(job: Job) -> bool:
    return job.source == "ashby" and job.raw_metadata.get("employer_publication_required") is True


def requires_staged_employer_proof(job: Job) -> bool:
    return requires_workable_employer_proof(job) or requires_ashby_employer_proof(job) or requires_compact_proof(job)


class TeamtailorPublicationProof(BaseModel):
    """Corroborated exact employer advertised publication and observed form."""
    model_config = ConfigDict(extra="forbid", frozen=True)
    job_id: str = Field(min_length=1)
    source: Literal["teamtailor"] = "teamtailor"
    board: str = Field(min_length=1)
    provider_posting_id: str = Field(min_length=1)
    canonical_url: str = Field(min_length=1)
    content_fingerprint: str = Field(min_length=1)
    content_identity: str = Field(pattern=r"^[0-9a-f]{64}$")
    authority: Literal["teamtailor_corroborated_employer_advertised_at"] = "teamtailor_corroborated_employer_advertised_at"
    published_at: AwareDatetime
    modified_at: AwareDatetime | None = None
    verified_at: AwareDatetime
    application_url: str = Field(min_length=1)
    observed_form_url: str = Field(min_length=1)
    application_evidence: Literal["visible_application_controls"] = "visible_application_controls"
    page_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    form_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def publication_order(self):
        if self.published_at > self.verified_at or self.modified_at is not None and not (
            self.published_at <= self.modified_at <= self.verified_at
        ):
            raise ValueError("invalid Teamtailor publication and edit order")
        return self

    @property
    def publication_at(self):
        return self.published_at

    def matches(self, job: Job) -> bool:
        from job_scout.application_proof import _exact
        from job_scout.teamtailor_identity import exact_teamtailor_coordinates

        raw = job.raw_metadata
        try:
            published = datetime.fromisoformat(raw["published_at"])
            article = datetime.fromisoformat(raw["article_published_at"])
            modified = datetime.fromisoformat(raw["modified_at"]) if raw["modified_at"] is not None else None
        except (KeyError, TypeError, ValueError):
            return False
        return (
            (self.job_id, self.source, self.board, self.provider_posting_id,
             self.canonical_url, self.content_fingerprint, self.application_url)
            == (job.id, job.source, job.source_board_id, job.source_job_id,
                str(job.canonical_url), job.content_fingerprint, str(job.apply_url))
            and job.apply_url is not None
            and exact_teamtailor_coordinates(self.canonical_url) == (self.board, self.provider_posting_id)
            and _exact(job, self.application_url) and _exact(job, self.observed_form_url)
            and raw.get("board") == self.board and raw.get("provider_posting_id") == self.provider_posting_id
            and raw.get("directApply") is True and raw.get("jobLocationType") == "TELECOMMUTE"
            and job.remote_status.value == "remote"
            and raw.get("applicant_countries") == sorted(job.eligible_countries)
            and raw.get("organization") == job.company
            and raw.get("content_identity") == self.content_identity
            and raw.get("page_sha256") == self.page_sha256 and raw.get("form_sha256") == self.form_sha256
            and published.utcoffset() is not None and article.utcoffset() is not None
            and (modified is None or modified.utcoffset() is not None)
            and published == article == job.posted_at == self.published_at and modified == self.modified_at
        )


class PinpointPublicationProof(BaseModel):
    """Employer-declared exact variant publication and observed form."""
    model_config = ConfigDict(extra="forbid", frozen=True)
    job_id: str = Field(min_length=1)
    source: Literal["pinpoint"] = "pinpoint"
    board: str = Field(min_length=1)
    provider_posting_id: str = Field(min_length=1)
    canonical_url: str = Field(min_length=1)
    content_fingerprint: str = Field(min_length=1)
    content_identity: str = Field(pattern=r"^[0-9a-f]{64}$")
    authority: Literal["pinpoint_employer_declared_date_posted"] = "pinpoint_employer_declared_date_posted"
    published_at: AwareDatetime
    modified_at: AwareDatetime | None = None
    valid_through: AwareDatetime | None = None
    verified_at: AwareDatetime
    application_url: str = Field(min_length=1)
    observed_form_url: str = Field(min_length=1)
    application_evidence: Literal["visible_application_controls"] = "visible_application_controls"
    page_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    form_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def publication_order(self):
        if self.published_at > self.verified_at or self.modified_at is not None and not (
            self.published_at <= self.modified_at <= self.verified_at
        ):
            raise ValueError("invalid Pinpoint publication and edit order")
        if self.valid_through is not None and self.valid_through <= self.verified_at:
            raise ValueError("Pinpoint expired")
        return self

    @property
    def publication_at(self):
        return self.published_at

    def matches(self, job: Job) -> bool:
        from job_scout.application_proof import _exact
        from job_scout.pinpoint_identity import exact_pinpoint_coordinates

        raw = job.raw_metadata
        try:
            published = datetime.fromisoformat(raw["published_at"])
            modified = datetime.fromisoformat(raw["modified_at"]) if raw["modified_at"] is not None else None
            deadline = datetime.fromisoformat(raw["valid_through"]) if raw["valid_through"] is not None else None
        except (KeyError, TypeError, ValueError):
            return False
        return (
            (self.job_id, self.source, self.board, self.provider_posting_id,
             self.canonical_url, self.content_fingerprint, self.application_url)
            == (job.id, job.source, job.source_board_id, job.source_job_id,
                str(job.canonical_url), job.content_fingerprint, str(job.apply_url))
            and job.apply_url is not None
            and exact_pinpoint_coordinates(self.canonical_url) == (self.board, self.provider_posting_id)
            and _exact(job, self.application_url) and _exact(job, self.observed_form_url)
            and raw.get("board") == self.board and raw.get("provider_posting_id") == self.provider_posting_id
            and raw.get("jobLocationType") == "TELECOMMUTE"
            and job.remote_status.value == "remote"
            and raw.get("applicant_countries") == sorted(job.eligible_countries)
            and raw.get("organization") == job.company
            and raw.get("content_identity") == self.content_identity
            and raw.get("page_sha256") == self.page_sha256 and raw.get("form_sha256") == self.form_sha256
            and published.utcoffset() is not None
            and (modified is None or modified.utcoffset() is not None)
            and published == job.posted_at == self.published_at and modified == self.modified_at
            and (deadline is None or deadline.utcoffset() is not None) and deadline == self.valid_through
        )


class RecruiteePublicationProof(BaseModel):
    """Exact employer offer and form, with a real calendar interval, not midnight."""
    model_config = ConfigDict(extra="forbid", frozen=True)
    job_id: str = Field(min_length=1)
    source: Literal["recruitee"] = "recruitee"
    board: str
    provider_posting_id: str
    canonical_url: str
    content_fingerprint: str
    content_identity: str = Field(pattern=r"^[0-9a-f]{64}$")
    company_id: str = Field(pattern=r"^[1-9][0-9]{0,19}$")
    internal_id: str = Field(pattern=r"^[1-9][0-9]{0,19}$")
    external_id: str = Field(pattern=r"^[1-9][0-9]{0,19}$")
    guid: str = Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")
    page_id: str = Field(pattern=r"^[1-9][0-9]{0,19}$")
    date_posted: str
    earliest_possible: AwareDatetime
    latest_possible: AwareDatetime
    verified_at: AwareDatetime
    post_response_observation: bool = False
    application_url: str
    page_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    form_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    application_evidence: Literal["visible_application_controls"] = "visible_application_controls"
    authority: Literal["recruitee_employer_calendar_publication"] = "recruitee_employer_calendar_publication"

    @model_validator(mode="after")
    def valid_interval(self):
        from job_scout.recruitee_publication import civil_publication_interval
        if civil_publication_interval(self.date_posted, self.verified_at, post_response_observation=self.post_response_observation) != (
            self.earliest_possible, self.latest_possible
        ):
            raise ValueError("publication interval does not match employer calendar day")
        return self

    @property
    def publication_at(self):
        # No exact time exists; never display a synthetic instant or age.
        return None

    def matches(self, job: Job) -> bool:
        from job_scout.application_proof import _exact
        from job_scout.recruitee_identity import exact_recruitee_coordinates

        raw = job.raw_metadata
        content = hashlib.sha256((job.description_text or "").encode()).hexdigest()
        fingerprint = hashlib.sha256(json.dumps(
            [self.company_id, job.title, content, sorted(job.eligible_countries)],
            separators=(",", ":"),
        ).encode()).hexdigest()
        return (
            (self.job_id, self.source, self.board, self.provider_posting_id,
             self.canonical_url, self.content_fingerprint, self.application_url)
            == (job.id, job.source, job.source_board_id, job.source_job_id,
                str(job.canonical_url), job.content_fingerprint, str(job.apply_url))
            and content == self.content_identity and fingerprint == self.content_fingerprint
            and raw.get("slug") == self.provider_posting_id and raw.get("organization") == job.company
            and job.posted_at is None and job.apply_url is not None
            and job.remote_status.value == "remote" and raw.get("review_only") is False
            and raw.get("applicant_countries") == sorted(job.eligible_countries)
            and exact_recruitee_coordinates(self.canonical_url) == (self.board, self.provider_posting_id)
            and _exact(job, self.application_url)
            and all(raw.get(k) == getattr(self, k) for k in (
                "company_id", "internal_id", "external_id", "guid", "page_id", "date_posted",
                "content_identity", "page_sha256", "form_sha256",
            ))
        )


# New provider authorities can be added as discriminated variants without
# changing the legacy OriginalPublicationProof/AshbyPublicationProof wire.
class _ExactEmployerPageProof(BaseModel):
    """Precise employer page publication and independently observed same-post form."""
    model_config = ConfigDict(extra="forbid", frozen=True)
    job_id: str = Field(min_length=1)
    board: str = Field(min_length=1)
    provider_posting_id: str = Field(min_length=1)
    canonical_url: str = Field(min_length=1)
    content_fingerprint: str = Field(min_length=1)
    content_identity: str = Field(pattern=r"^[0-9a-f]{64}$")
    published_at: AwareDatetime
    modified_at: AwareDatetime | None = None
    valid_through: AwareDatetime | None = None
    verified_at: AwareDatetime
    application_url: str = Field(min_length=1)
    observed_form_url: str = Field(min_length=1)
    application_evidence: Literal["visible_application_controls"] = "visible_application_controls"
    page_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    form_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def publication_order(self):
        if self.published_at > self.verified_at or self.modified_at is not None and self.modified_at > self.verified_at:
            raise ValueError("invalid employer publication/edit order")
        if self.valid_through is not None and self.valid_through <= self.verified_at:
            raise ValueError("employer posting expired")
        return self

    @property
    def publication_at(self):
        return self.published_at

    def _matches(self, job, *, coordinates, source):
        from job_scout.application_proof import _exact

        raw = job.raw_metadata
        try:
            published = datetime.fromisoformat(raw["published_at"])
            changed = datetime.fromisoformat(raw["modified_at"]) if raw["modified_at"] is not None else None
            deadline = datetime.fromisoformat(raw["valid_through"]) if raw["valid_through"] is not None else None
        except (KeyError, TypeError, ValueError):
            return False
        return (
            (self.job_id, source, self.board, self.provider_posting_id, self.canonical_url,
             self.content_fingerprint, self.application_url) == (
                job.id, job.source, job.source_board_id, job.source_job_id, str(job.canonical_url),
                job.content_fingerprint,str(job.apply_url))
            and job.apply_url is not None and coordinates(self.canonical_url) == (self.board,self.provider_posting_id)
            and _exact(job,self.application_url) and _exact(job,self.observed_form_url)
            and raw.get("board") == self.board and raw.get("provider_posting_id") == self.provider_posting_id
            and raw.get("organization") == job.company
            and (raw.get("remote_authority") == "personio_ssr_corroborated_remote_country" if source == "personio"
                 else raw.get("jobLocationType") == "TELECOMMUTE")
            and job.remote_status.value == "remote" and raw.get("applicant_countries") == sorted(job.eligible_countries)
            and raw.get("content_identity") == self.content_identity
            and raw.get("page_sha256") == self.page_sha256 and raw.get("form_sha256") == self.form_sha256
            and published.utcoffset() is not None and published == self.published_at == job.posted_at
            and (changed is None or changed.utcoffset() is not None) and changed == self.modified_at
            and (deadline is None or deadline.utcoffset() is not None) and deadline == self.valid_through
        )


class PersonioPublicationProof(_ExactEmployerPageProof):
    source: Literal["personio"] = "personio"
    authority: Literal["personio_ssr_employer_published_at"] = "personio_ssr_employer_published_at"
    company_id: str = Field(pattern=r"^[1-9][0-9]{0,19}$")
    created_at: AwareDatetime

    @model_validator(mode="after")
    def chronology(self):
        if self.created_at > self.published_at or self.modified_at is not None and self.modified_at < self.created_at:
            raise ValueError("invalid Personio creation/publication chronology")
        return self

    def matches(self, job: Job):
        from job_scout.personio_identity import exact_personio_coordinates

        try:
            created = datetime.fromisoformat(job.raw_metadata["created_at"])
            observed = datetime.fromisoformat(job.raw_metadata["published_at"])
        except (KeyError,ValueError,TypeError):
            return False
        return (self._matches(job,coordinates=exact_personio_coordinates,source=self.source)
                and job.raw_metadata.get("company_id") == self.company_id
                and created.utcoffset() is not None and created == self.created_at
                and observed.utcoffset() == self.published_at.utcoffset()
                and job.raw_metadata.get("structured_day") == self.published_at.date().isoformat())


class BreezyPublicationProof(_ExactEmployerPageProof):
    source: Literal["breezy"] = "breezy"
    authority: Literal["breezy_employer_declared_date_posted"] = "breezy_employer_declared_date_posted"

    @model_validator(mode="after")
    def chronology(self):
        if self.modified_at is not None and self.modified_at < self.published_at:
            raise ValueError("invalid Breezy publication/edit chronology")
        return self

    def matches(self, job: Job):
        from job_scout.breezy_identity import exact_breezy_coordinates

        return self._matches(job,coordinates=exact_breezy_coordinates,source=self.source)


EmployerPublicationProof = Annotated[GemPublicationProof | WorkablePublicationProof | TeamtailorPublicationProof | PinpointPublicationProof | RecruiteePublicationProof | PersonioPublicationProof | BreezyPublicationProof | CoreCompactPublicationProof, Field(discriminator="source")]
EMPLOYER_PUBLICATION_PROOF_TYPES = (GemPublicationProof, WorkablePublicationProof, TeamtailorPublicationProof, PinpointPublicationProof, RecruiteePublicationProof, PersonioPublicationProof, BreezyPublicationProof, CoreCompactPublicationProof)
MANDATORY_EMPLOYER_PUBLICATION_PROVIDERS = frozenset({"gem", "teamtailor", "pinpoint", "recruitee", "personio", "breezy"})


def delivery_posting_freshness_disposition(
    *,
    job: Job,
    proof: OriginalPublicationProof | AshbyPublicationProof | EmployerPublicationProof | None,
    require_original_proof: bool,
    max_age_hours: int | None,
    unknown_policy: UnknownEligibilityPolicy,
    evaluated_at: datetime | None,
) -> str | None:
    """Preserve the legacy path; the opted-in path trusts only bound original proof."""
    # A proof-staged employer row must not be released by any legacy caller
    # that omits the field or supplies an unrelated original-publication proof.
    if requires_workable_employer_proof(job):
        if not isinstance(proof, WorkablePublicationProof):
            return "posting_age_unknown"
        require_original_proof = True
    if requires_ashby_employer_proof(job):
        if not isinstance(proof, AshbyPublicationProof):
            return "posting_age_unknown"
        require_original_proof = True
    if requires_compact_proof(job):
        if not isinstance(proof, CoreCompactPublicationProof):
            return "posting_age_unknown"
        require_original_proof = True
    if not require_original_proof:
        return posting_freshness_disposition(
            posted_at=job.posted_at,
            max_age_hours=max_age_hours,
            unknown_policy=unknown_policy,
            evaluated_at=evaluated_at,
        )
    if evaluated_at is None or evaluated_at.utcoffset() is None:
        return "posting_time_invalid"
    if proof is None or not proof.matches(job):
        return "posting_age_unknown"
    if isinstance(proof, RecruiteePublicationProof):
        if proof.verified_at > evaluated_at or proof.latest_possible > evaluated_at:
            return "posting_time_invalid"
        cutoff = evaluated_at - timedelta(hours=min(max_age_hours if max_age_hours is not None else 72, 72))
        if proof.latest_possible < cutoff:
            return "stale_posting"
        if proof.earliest_possible < cutoff or evaluated_at >= proof.verified_at + timedelta(hours=6):
            return "posting_age_unknown"
        return None
    if proof.verified_at > evaluated_at or proof.publication_at > evaluated_at:
        return "posting_time_invalid"
    if isinstance(proof, CoreCompactPublicationProof) and evaluated_at >= proof.expires_at:
        return "posting_age_unknown"
    if isinstance(proof, (PinpointPublicationProof, PersonioPublicationProof, BreezyPublicationProof)) and proof.valid_through is not None and evaluated_at >= proof.valid_through:
        return "posting_age_unknown"
    # A captured form is a bounded observation, not perpetual acceptance.
    # Never release with that evidence after the existing uncertain Review TTL.
    if isinstance(proof, (AshbyPublicationProof, *EMPLOYER_PUBLICATION_PROOF_TYPES)) and evaluated_at >= proof.verified_at + timedelta(hours=6):
        return "posting_age_unknown"
    return posting_freshness_disposition(
        posted_at=proof.publication_at,
        max_age_hours=min(max_age_hours if max_age_hours is not None else 72, 72),
        unknown_policy=UnknownEligibilityPolicy.REJECT,
        evaluated_at=evaluated_at,
    )
