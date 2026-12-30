"""Scoped compact core-ATS observation, never an ordinary rematch input."""
from __future__ import annotations

import hashlib
import json
import re
from datetime import timedelta
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_serializer, model_validator

from job_scout.domain.models import Job, JobMatch

MARKER = "scoped_compact_core_v1"
SOURCES = frozenset({"lever", "smartrecruiters"})


def requires_compact_proof(job: Job) -> bool:
    return job.source in SOURCES and MARKER in job.raw_metadata


def _digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def match_digest(match: JobMatch) -> str:
    return _digest(match.model_dump(mode="json"))


def compact_payload_digest(job: Job) -> str:
    payload = job.model_dump(mode="json")
    payload["eligible_countries"] = sorted(payload["eligible_countries"])
    payload.pop("last_seen_at", None)
    payload.pop("discovered_at", None)
    return _digest(payload)


def compact_observation(job: Job, scope: str) -> Job:
    """Called only after full native match; preserve existing exact content dedupe hash."""
    from job_scout.dedupe.resolver import DEDUPE_VERSION, delivery_keys

    if job.source not in SOURCES or not job.description_text or requires_compact_proof(job):
        raise ValueError("compact observation held")
    key = next((value for kind, value in delivery_keys(job) if kind == DEDUPE_VERSION), None)
    return job.model_copy(update={
        "description_text": None, "description_html": None, "offices": [],
        "raw_metadata": {MARKER: {"scope": scope, "dedupe_sha256": key}},
    })


def carried_compact_hold(job: Job, *, previous_key=None, same_content=False) -> None:
    """Ordinary refresh of a marked identity cannot remove its hold."""
    if requires_compact_proof(job):
        return
    compact = compact_observation(job, "unbound") if job.description_text else job.model_copy(
        update={"description_text": None, "description_html": None, "offices": [], "raw_metadata": {MARKER: None}},
    )
    if not job.description_text and same_content and type(previous_key) is str and re.fullmatch(r"[0-9a-f]{64}", previous_key):
        compact.raw_metadata[MARKER] = {"scope": None, "dedupe_sha256": previous_key}
    job.description_text = None
    job.description_html = None
    job.offices = []
    job.raw_metadata = compact.raw_metadata
    if isinstance(job.raw_metadata.get(MARKER), dict):
        job.raw_metadata[MARKER]["scope"] = None


def compact_dedupe_key(job: Job) -> str | None:
    marker = job.raw_metadata.get(MARKER)
    if (not requires_compact_proof(job) or not isinstance(marker, dict)
            or job.description_text is not None or job.description_html is not None):
        return None
    key = marker.get("dedupe_sha256")
    return key if type(key) is str and re.fullmatch(r"[0-9a-f]{64}", key) else None


class CoreCompactPublicationProof(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    source: Literal["lever", "smartrecruiters"]
    job_id: str
    board: str
    provider_posting_id: str
    canonical_url: str
    application_url: str
    observed_form_url: str
    form_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    form_requests: int = Field(strict=True, ge=1, le=2)
    artifact_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    source_record_id: str = Field(min_length=1, max_length=256)
    published_at: AwareDatetime
    detail_observed_at: AwareDatetime
    verified_at: AwareDatetime
    expires_at: AwareDatetime
    client_id: str
    managed_revision: int = Field(strict=True, ge=1)
    match_scope_id: str
    brief_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    destination_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    match_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    compact_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    mandatory_only_verified: Literal["mandatory_only_verified"] | None = None

    @model_serializer(mode="wrap")
    def serialize_proof(self, handler):
        data = handler(self)
        # Preserve previous strong-proof bytes, including nested requests.
        if self.mandatory_only_verified is None:
            data.pop("mandatory_only_verified", None)
        return data

    @model_validator(mode="after")
    def check_times(self):
        if not self.published_at <= self.detail_observed_at <= self.verified_at < self.expires_at <= min(
            self.verified_at + timedelta(hours=6), self.published_at + timedelta(hours=72)
        ):
            raise ValueError("compact observation held")
        return self

    @property
    def publication_at(self):
        return self.published_at

    def provenance_sha256(self):
        # All proof fields except the compact payload digest, which itself
        # independently commits to this marker and the complete compact Job.
        return _digest(self.model_dump(mode="json", exclude={"compact_sha256"}))

    def matches(self, job):
        from job_scout.application_proof import _exact

        marker = job.raw_metadata.get(MARKER)
        return (
            requires_compact_proof(job) and isinstance(marker, dict)
            and marker.get("scope") == self.match_scope_id
            and marker.get("artifact_sha256") == self.artifact_sha256
            and marker.get("source_record_id") == self.source_record_id
            and marker.get("provenance_sha256") == self.provenance_sha256()
            and job.description_text is None and job.description_html is None
            and (self.source, self.job_id, self.board, self.provider_posting_id, self.canonical_url,
                 self.application_url, self.published_at) ==
                (job.source, job.id, job.source_board_id, job.source_job_id, str(job.canonical_url),
                 str(job.apply_url), job.posted_at)
            and job.remote_status.value == "remote" and "United States" in job.eligible_countries
            and _exact(job, self.application_url) and _exact(job, self.observed_form_url)
            and compact_payload_digest(job) == self.compact_sha256
        )

    def matches_request_match(self, request, match):
        return (
            (self.client_id, self.match_scope_id, self.brief_sha256, self.destination_sha256)
            == (request.client_id, request.match_scope_id, request.brief_sha256, request.destination_config_sha256)
            and request.brief_revision_id == f"operator-r{self.managed_revision}"
            and self.detail_observed_at <= match.evaluated_at <= self.verified_at
            and match.client_id == self.client_id and match.job_id == self.job_id
            and match.decision.value == ("possible_match" if self.mandatory_only_verified else "strong_match")
            and (self.mandatory_only_verified is None or (
                not match.rejection_reasons
                and not any(reason.startswith("needs review:") for reason in match.matched_reasons)
            ))
            and match_digest(match) == self.match_sha256
        )
