"""Compact uncertain discovery evidence, not an eligibility or delivery record."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Literal
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from job_scout.breezy_identity import exact_breezy_coordinates
from job_scout.collectors.workable import _BOARD as _WORKABLE_BOARD
from job_scout.collectors.workable import _CODE as _WORKABLE_CODE
from job_scout.domain.models import RuleIntent
from job_scout.gem_identity import _GEM_BOARD, _GEM_POST
from job_scout.headcountlabs import (
    EUROPE_REGION_COUNTRIES,
    HEADCOUNTLABS_ATTRIBUTION,
    US_REGION_COUNTRIES,
    _countries_from_brief,
    unwrap_field,
)
from job_scout.history import source_identity
from job_scout.matching.matcher import _management_title_kind
from job_scout.operator_transport import seal_evidence, transport_key
from job_scout.personio_identity import exact_personio_coordinates
from job_scout.pinpoint_identity import exact_pinpoint_coordinates
from job_scout.teamtailor_identity import exact_teamtailor_coordinates

if TYPE_CHECKING:
    from job_scout.headcountlabs import HeadcountLabsLead
    from job_scout.search_brief import SearchBrief


_MAX_REVIEW_TTL = timedelta(hours=6)
_MAX_ADVERTISED_AGE = timedelta(hours=72)
_CONTEXT = "jobsift-private-discovery-review-v1:"
_BOARD = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_COUNTRY_CODE = re.compile(r"[A-Z]{2}")
_POSTING_PATH = re.compile(r"/([A-Za-z0-9][A-Za-z0-9._-]{0,127})/([a-f0-9-]{36})(?:/application)?")
AshbyMissingProof = Literal["original_publication", "application_acceptance"]


class ReviewEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["discovery-review-v1"] = "discovery-review-v1"
    disposition: Literal["uncertain_review_only"] = "uncertain_review_only"
    attribution: Literal["Data discovered via Headcount Labs (ODbL 1.0)"] = HEADCOUNTLABS_ATTRIBUTION
    provider: Literal["ashby"] = "ashby"
    board: str = Field(max_length=128, min_length=1)
    provider_posting_id: UUID
    canonical_url: str = Field(max_length=220)
    title: str = Field(max_length=160, min_length=1)
    employer: str = Field(max_length=160, min_length=1)
    client_id: str = Field(max_length=128, min_length=1)
    brief_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    region: Literal["us", "eu"]
    countries_matching_scope: tuple[str, ...] = Field(min_length=1, max_length=40)
    observed_at: AwareDatetime
    advertised_at: AwareDatetime
    expires_at: AwareDatetime
    advertised_source: Literal["headcountlabs_source_posted_at_unverified", "ashby_public_board_latest_publication"] = (
        "headcountlabs_source_posted_at_unverified"
    )
    missing_proof: tuple[AshbyMissingProof, AshbyMissingProof] = (
        "original_publication", "application_acceptance"
    )
    original_publication_verified: Literal[False] = False
    application_acceptance_verified: Literal[False] = False

    def _exact_canonical_link(self) -> bool:
        return bool(_BOARD.fullmatch(self.board)) and (
            self.canonical_url == f"https://jobs.ashbyhq.com/{self.board}/{self.provider_posting_id}"
        )

    @model_validator(mode="after")
    def enforce_boundaries(self) -> ReviewEvidence:
        regional = US_REGION_COUNTRIES if self.region == "us" else EUROPE_REGION_COUNTRIES
        if (
            not self._exact_canonical_link()
            or not set(self.countries_matching_scope).issubset(regional)
            or tuple(sorted(set(self.countries_matching_scope))) != self.countries_matching_scope
            or not self.advertised_at <= self.observed_at < self.expires_at
            or self.expires_at > min(
                self.observed_at + _MAX_REVIEW_TTL, self.advertised_at + _MAX_ADVERTISED_AGE
            )
            or self.missing_proof != ("original_publication", "application_acceptance")
        ):
            raise ValueError("invalid uncertain review evidence")
        return self



class WorkableReviewEvidence(ReviewEvidence):
    """Exact public employer observation; neither original date nor acceptance is proved."""

    provider: Literal["workable"] = "workable"
    provider_posting_id: str = Field(min_length=8, max_length=24)
    attribution: Literal["Observed on the employer’s Workable posting"] = (
        "Observed on the employer’s Workable posting"
    )
    advertised_source: Literal["workable_public_detail_advertised_at"] = (
        "workable_public_detail_advertised_at"
    )

    def _exact_canonical_link(self) -> bool:
        return (
            bool(_WORKABLE_BOARD.fullmatch(self.board)) and not self.board.endswith("-")
            and bool(_WORKABLE_CODE.fullmatch(self.provider_posting_id))
            and self.canonical_url == f"https://apply.workable.com/{self.board}/j/{self.provider_posting_id}"
        )

class GemReviewEvidence(ReviewEvidence):
    """Exact public post signal, never parent-vacancy age or open-form proof."""

    provider: Literal["gem"] = "gem"
    provider_posting_id: str = Field(min_length=1, max_length=200)
    attribution: Literal["Observed on the employer’s Gem posting"] = (
        "Observed on the employer’s Gem posting"
    )
    advertised_source: Literal["gem_first_post_published_at_unverified_parent"] = (
        "gem_first_post_published_at_unverified_parent"
    )

    def _exact_canonical_link(self) -> bool:
        return (
            bool(_GEM_BOARD.fullmatch(self.board))
            and bool(_GEM_POST.fullmatch(self.provider_posting_id))
            and self.canonical_url == f"https://jobs.gem.com/{self.board}/{self.provider_posting_id}"
        )


class PinpointReviewEvidence(ReviewEvidence):
    """Advertised opening date for one posting variant, not verified parent publication."""

    provider: Literal["pinpoint"] = "pinpoint"
    attribution: Literal["Observed on the employer’s Pinpoint posting"] = (
        "Observed on the employer’s Pinpoint posting"
    )
    advertised_source: Literal["pinpoint_public_page_latest_opening_at"] = (
        "pinpoint_public_page_latest_opening_at"
    )

    def _exact_canonical_link(self) -> bool:
        return exact_pinpoint_coordinates(self.canonical_url) == (self.board, str(self.provider_posting_id))


class TeamtailorReviewEvidence(ReviewEvidence):
    """Employer-declared advert date, not original parent-vacancy publication."""

    provider: Literal["teamtailor"] = "teamtailor"
    provider_posting_id: str = Field(min_length=1, max_length=20)
    attribution: Literal["Observed on the employer’s Teamtailor posting"] = (
        "Observed on the employer’s Teamtailor posting"
    )
    advertised_source: Literal["teamtailor_public_page_advertised_at"] = (
        "teamtailor_public_page_advertised_at"
    )

    def _exact_canonical_link(self) -> bool:
        return exact_teamtailor_coordinates(self.canonical_url) == (self.board, self.provider_posting_id)


class BreezyReviewEvidence(ReviewEvidence):
    """One employer-declared posting date, not verified parent publication or acceptance."""

    provider: Literal["breezy"] = "breezy"
    provider_posting_id: str = Field(min_length=10, max_length=32)
    attribution: Literal["Observed on the employer’s Breezy posting"] = (
        "Observed on the employer’s Breezy posting"
    )
    advertised_source: Literal["breezy_public_page_date_posted_unverified_parent"] = (
        "breezy_public_page_date_posted_unverified_parent"
    )

    def _exact_canonical_link(self) -> bool:
        return exact_breezy_coordinates(self.canonical_url) == (self.board, self.provider_posting_id)


class PersonioReviewEvidence(ReviewEvidence):
    """Exact employer publication signal; candidate form acceptance remains unproved."""

    provider: Literal["personio"] = "personio"
    provider_posting_id: str = Field(min_length=1, max_length=20)
    employer_company_id: str = Field(pattern=r"^[1-9][0-9]{0,19}$")
    content_identity: str = Field(pattern=r"^[0-9a-f]{64}$")
    created_at: AwareDatetime
    attribution: Literal["Observed on the employer’s Personio posting"] = (
        "Observed on the employer’s Personio posting"
    )
    advertised_source: Literal["personio_public_ssr_employer_published_at"] = (
        "personio_public_ssr_employer_published_at"
    )

    def _exact_canonical_link(self) -> bool:
        return (
            exact_personio_coordinates(self.canonical_url) == (self.board, self.provider_posting_id)
            and self.created_at <= self.advertised_at
        )


def _compact(value: str, limit: int) -> str:
    return " ".join(value.split())[:limit].strip()


def _stable_brief_fingerprint(brief: SearchBrief) -> str:
    def canonical(value):
        if isinstance(value, (set, frozenset)):
            return sorted(value)
        if isinstance(value, dict):
            return {key: canonical(item) for key, item in value.items()}
        if isinstance(value, (tuple, list)):
            return [canonical(item) for item in value]
        return value

    return hashlib.sha256(json.dumps(
        canonical(brief.model_dump()), sort_keys=True, separators=(",", ":"),
    ).encode()).hexdigest()


def _exact_ashby_identity(lead: HeadcountLabsLead) -> tuple[str, UUID] | None:
    raw = lead.discovered_url
    if not raw or len(raw) > 2048 or not raw.isascii() or any(ord(ch) <= 32 or ch == "\\" for ch in raw):
        return None
    try:
        url = urlsplit(raw)
        match = _POSTING_PATH.fullmatch(url.path)
        if url.scheme != "https" or url.netloc != "jobs.ashbyhq.com" or match is None:
            return None
        board, token = match.groups()
        posting = UUID(token)
        if (
            str(posting) != token or lead.provider_posting_id != token
            or source_identity(raw) != ("ashby", board, token)
            or (lead.ats_candidate or {}).get("target_identity") != f"ashby:{board}"
            or lead.source_posting_evidence.get("source_posting_id") not in {None, token}
        ):
            return None
        return board, posting
    except (TypeError, ValueError):
        return None


def known_ashby_withdrawal(lead: HeadcountLabsLead, brief: SearchBrief) -> tuple[str, str] | None:
    """Withdraw only trusted exact identities with a positive contradiction."""
    evidence = lead.source_posting_evidence
    if lead.source_platform != "ashby":
        return None
    regions = US_REGION_COUNTRIES if lead.region == "us" else EUROPE_REGION_COUNTRIES
    scope = set(_countries_from_brief(brief, ())) & set(regions)
    countries = evidence.get("observed_country_codes")
    check = evidence.get("latest_application_check")
    outcome = check.get("result") if isinstance(check, dict) else None
    reason = lead.rejection_reason
    explicit_negative = (
        evidence.get("known_index_contradiction") is True
        or reason == "closed_application" and outcome in {"closed", "broken", "unavailable"}
        or reason == "posting_not_listed" and evidence.get("posting_status") not in {None, "listed", "unknown"}
        or reason in {"stale_index_record", "role_miss"}
        or reason == "wrong_work_mode" and evidence.get("observed_work_arrangement") in {"hybrid", "onsite", "on_site"}
        # Headcount reports wrong_region relative to a single API chunk.
        # Withdraw only when known employer country contradicts the entire brief.
        or reason == "wrong_region" and bool(scope) and isinstance(countries, (list, tuple))
        and bool(countries) and not (scope & set(countries))
    )
    if not explicit_negative:
        return None
    try:
        raw = lead.discovered_url or lead.private_review_url
        if not raw or len(raw) > 2048 or not raw.isascii() or any(ord(ch) <= 32 or ch == chr(92) for ch in raw):
            return None
        url = urlsplit(raw)
        match = _POSTING_PATH.fullmatch(url.path)
        if url.scheme != "https" or url.netloc != "jobs.ashbyhq.com" or match is None:
            return None
        board, token = match.groups()
        if str(UUID(token)) != token or lead.provider_posting_id not in {None, token}:
            return None
        if lead.source_posting_evidence.get("source_posting_id") not in {None, token}:
            return None
        return board, token
    except (TypeError, ValueError):
        return None


def deferred_ashby_evidence(
    lead: HeadcountLabsLead, brief: SearchBrief, *, observed_at: datetime,
) -> ReviewEvidence | None:
    """Hold contradictory or insufficient index evidence; never verify by proxy."""
    indexed = lead.source_posting_evidence
    if (
        observed_at.utcoffset() is None or lead.region not in {"us", "eu"}
        or lead.rejection_reason is not None or lead.source_platform != "ashby"
        or indexed.get("posting_status") != "listed"
        or indexed.get("known_index_contradiction") is True
        or indexed.get("observed_work_arrangement") != "remote"
        or brief.target_market.intent is not RuleIntent.MUST
    ):
        return None
    identity = _exact_ashby_identity(lead)
    title, employer = _compact(lead.title, 160), _compact(lead.employer_name, 160)
    normalized = title.casefold()
    if (
        identity is None or not employer
        or not any(role.casefold().strip() in normalized for role in brief.target_roles if role.strip())
        or any(word.casefold().strip() in normalized for word in
               (*brief.excluded_titles, *brief.avoid_terms) if word.strip())
        or (brief.management_roles is RuleIntent.AVOID and _management_title_kind(title))
    ):
        return None
    check = indexed.get("latest_application_check")
    if isinstance(check, dict) and (
        check.get("result") not in (None, "available", "unknown", "unchecked")
    ):
        return None
    countries = indexed.get("observed_country_codes")
    if not isinstance(countries, (tuple, list)):
        return None
    regional = US_REGION_COUNTRIES if lead.region == "us" else EUROPE_REGION_COUNTRIES
    scope_countries = set(_countries_from_brief(brief, ())) & set(regional)
    intersection = tuple(sorted(scope_countries & {
        code for code in countries if isinstance(code, str) and _COUNTRY_CODE.fullmatch(code)
    }))
    if not intersection or len(intersection) > 40 or len(brief.client_id) > 128:
        return None
    if brief.work_mode.intent is not RuleIntent.MUST or "remote" not in brief.work_mode.modes:
        return None
    max_age = min(_MAX_ADVERTISED_AGE, timedelta(hours=brief.posting_freshness.max_age_hours or 72))
    advertised_value = unwrap_field(indexed.get("source_posted_at"))
    try:
        advertised = datetime.fromisoformat(advertised_value)
        if advertised.utcoffset() is None or not timedelta(0) <= observed_at - advertised < max_age:
            return None
    except (TypeError, ValueError, OverflowError):
        return None
    board, posting = identity
    return ReviewEvidence(
        board=board, provider_posting_id=posting,
        canonical_url=f"https://jobs.ashbyhq.com/{board}/{posting}",
        title=title, employer=employer, client_id=brief.client_id,
        brief_sha256=_stable_brief_fingerprint(brief), region=lead.region,
        countries_matching_scope=intersection, observed_at=observed_at.astimezone(UTC),
        advertised_at=advertised.astimezone(UTC),
        expires_at=min(observed_at + _MAX_REVIEW_TTL, advertised + max_age),
    )


@dataclass(frozen=True)
class PrivateReviewHandoff:
    """Explicit in-memory adapter. No default key, reader, output, or destination."""

    request_id: UUID
    encoded_key: str = field(repr=False)
    receive_sealed: Callable[[str], None] = field(repr=False)

    def deliver(self, evidence: ReviewEvidence) -> None:
        key = transport_key(self.encoded_key)
        if key is None:
            raise ValueError("private discovery review transport is not configured")
        envelope = seal_evidence(
            key, evidence.model_dump_json().encode("utf-8"),
            context=_CONTEXT + str(self.request_id),
        )
        self.receive_sealed(envelope)
