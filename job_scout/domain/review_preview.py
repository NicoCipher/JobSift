"""Purpose-bound public Review receipt; never a posting, match, or export history."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Literal
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, uuid5

from pydantic import AwareDatetime, Field

from job_scout.domain.daily_batch import BatchModel

REVIEW_PURPOSE = "needs_review"
REVIEW_DISPOSITION = "Needs Review — Not Verified"
REVIEW_MATCHING_SCOPE = "paired-us-europe"
REVIEW_CLIENTS = frozenset({"nicocipher", "europe_software_remote_v1"})
REVIEW_PROVIDERS = frozenset({"ashby", "workable", "gem", "pinpoint", "teamtailor", "breezy"})


def review_key(provider: str, board: str, posting_id: str) -> str:
    values = (provider, board, posting_id)
    if provider not in REVIEW_PROVIDERS or not all(v and "|" not in v for v in values):
        raise ValueError("invalid exact Review posting identity")
    return "|".join((REVIEW_MATCHING_SCOPE, *values))


class ReviewPreviewRow(BatchModel):
    """Only fields explicitly approved for the shared workbook surface."""

    canonical_url: str = Field(min_length=1, max_length=220)
    title: str = Field(min_length=1, max_length=160)
    employer: str = Field(min_length=1, max_length=160)

    def export(self) -> dict[str, str]:
        return {
            "Job Link": self.canonical_url,
            "Job Title": self.title,
            "Company Name": self.employer,
            "Review Disposition": REVIEW_DISPOSITION,
        }


class ReviewPreviewRequest(BatchModel):
    purpose: Literal["needs_review"] = REVIEW_PURPOSE
    client_id: str
    destination: str
    destination_id: str
    destination_config_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    verified_destination_id: str
    verified_config_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    policy_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    preview_key: str
    idempotency_key: str
    row: ReviewPreviewRow


def receipt_generation(request: ReviewPreviewRequest) -> str:
    # No ordinary batch-item FK is manufactured.  Bind the immutable public row,
    # purpose, parent and exact opt-in policy into the generation identity.
    payload = json.dumps(request.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
    return str(uuid5(NAMESPACE_URL, "review-preview-generation-v1:" + payload))


def same_review_link(candidate: str, existing: str) -> bool:
    """Exact ATS posting path, or its application path, not a title heuristic."""
    try:
        first, second = urlsplit(candidate), urlsplit(existing.strip())
        path = first.path.rstrip("/")
        if (
            first.scheme != "https"
            or second.scheme != "https"
            or first.netloc.casefold() != second.netloc.casefold()
        ):
            return False
        if second.path.rstrip("/") in {path, path + "/application", path + "/apply"}:
            return True
        # These providers use an exact /applications/new route. The existing
        # history-only coordinate parsers also recognize an official posting
        # alias, not a parent requisition or title heuristic. This is comparison
        # against an already visible row, never authorization to fetch a URL.
        # Ignore tracking/query/fragment and a trailing slash only for this
        # comparison, as the previous direct-path duplicate check does.
        from job_scout.pinpoint_identity import (
            exact_pinpoint_coordinates,
            pinpoint_history_coordinates,
        )
        from job_scout.teamtailor_identity import exact_teamtailor_coordinates

        visible = second._replace(
            netloc=second.netloc.casefold(),
            path=second.path.rstrip("/"),
            query="",
            fragment="",
        ).geturl()
        pinpoint = exact_pinpoint_coordinates(candidate)
        if pinpoint is not None:
            return pinpoint_history_coordinates(visible) == pinpoint
        teamtailor = exact_teamtailor_coordinates(candidate)
        return (
            teamtailor is not None
            and exact_teamtailor_coordinates(
                visible,
                allow_application=True,
            )
            == teamtailor
        )
    except ValueError:
        return False


class ReviewPreviewResult(BatchModel):
    """The existing batch journal's distinct preview result, never a DailyBatchResult."""

    batch_id: str
    generation_id: str
    request: ReviewPreviewRequest
    status: Literal["prepared", "failed", "delivered"]
    assembled_at: AwareDatetime
    delivered_at: datetime | None = None
    error: str | None = None
    selected_count: Literal[1] = 1

    @property
    def items(self) -> tuple[ReviewPreviewRow, ...]:
        return (self.request.row,)
