from __future__ import annotations

import hashlib
import json
import re
import uuid
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta

import httpx

from job_scout.domain.models import (
    CollectionResult,
    CollectionStatus,
    EmploymentType,
    Job,
    RemoteStatus,
    SourceTarget,
)
from job_scout.normalization.core import content_fingerprint, html_to_text
from job_scout.normalization.country_codes import country_name

_ORIGIN = "https://apply.workable.com"
_BOARD = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,62})", re.ASCII)
_CODE = re.compile(r"[A-Z0-9]{8,24}", re.ASCII)
_WORKPLACE = {
    "remote": RemoteStatus.REMOTE,
    "hybrid": RemoteStatus.HYBRID,
    "on-site": RemoteStatus.ONSITE,
    "onsite": RemoteStatus.ONSITE,
}
_UA = "JobSift source verification (public read only)"
_EMPLOYMENT = {
    "full-time": EmploymentType.FULL_TIME,
    "part-time": EmploymentType.PART_TIME,
    "contract": EmploymentType.CONTRACT,
    "temporary": EmploymentType.TEMPORARY,
    "internship": EmploymentType.INTERNSHIP,
}


def _utc_day(value: object) -> date | None:
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _original_day(row: dict) -> date | None:
    published = _utc_day(row.get("published_on"))
    # A later publishing date may represent a repost. If the record was
    # created then published on the same day, it cannot predate that day.
    return (
        published
        if published is not None and published == _utc_day(row.get("created_at"))
        else None
    )


@dataclass(frozen=True)
class WorkableCollectedObservation:
    """In-process, already-requested employer widget/detail data for one posting."""
    target: SourceTarget
    widget_response_url: str
    widget_row: dict
    detail_response: httpx.Response
    widget_observed_at: datetime
    detail_observed_at: datetime


def _unique_object(pairs):
    items = {}
    for key, value in pairs:
        if key in items:
            raise ValueError("ambiguous Workable publication observation")
        items[key] = value
    return items


class WorkableCollector:
    """Bounded collector for explicitly approved public Workable boards."""

    source = "workable"

    def __init__(
        self,
        client: httpx.Client | None = None,
        *,
        detail_budget: int = 24,
        require_employer_proof: bool = False,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if not 0 <= detail_budget <= 50:
            raise ValueError("Workable detail budget out of range")
        self.client = client or httpx.Client(
            timeout=10, headers={"User-Agent": _UA}, follow_redirects=False
        )
        self._owns_client = client is None
        self.detail_budget = detail_budget
        self.require_employer_proof = require_employer_proof
        self.detail_budget_exhausted = False
        self.clock = clock or (lambda: datetime.now(UTC))

    def close(self) -> None:
        if self._owns_client:
            self.client.close()

    def _result(self, target, status, *, error=None, jobs=None, raw=None) -> CollectionResult:
        return CollectionResult(
            source=self.source,
            target=target,
            status=status,
            jobs=jobs or [],
            errors=[error] if error else [],
            raw_postings_received=raw,
        )

    def collect(
        self, target: SourceTarget, *,
        publication_observer: Callable[[WorkableCollectedObservation], None] | None = None,
    ) -> CollectionResult:
        self.detail_budget_exhausted = False
        board = target.board_id.strip().casefold()
        if _BOARD.fullmatch(board) is None or board.endswith("-"):
            return self._result(
                target, CollectionStatus.INVALID_TARGET, error="invalid Workable board"
            )
        if publication_observer is not None:
            from job_scout.production_registry import WORKABLE_ALLOWED_BOARDS
            if target.board_id != board or board not in WORKABLE_ALLOWED_BOARDS:
                return self._result(target, CollectionStatus.INVALID_TARGET, error="unapproved proof board")
        capture_widgets = False
        try:
            response = self.client.get(
                f"{_ORIGIN}/api/v1/widget/accounts/{board}", follow_redirects=False
            )
            statuses = {
                404: CollectionStatus.INVALID_TARGET,
                401: CollectionStatus.AUTHENTICATION_FAILURE,
                403: CollectionStatus.FORBIDDEN,
                429: CollectionStatus.RATE_LIMITED,
            }
            if response.status_code != 200:
                status = statuses.get(response.status_code, CollectionStatus.PROVIDER_ERROR)
                if response.status_code == 403 and "retry-after" in response.headers:
                    status = CollectionStatus.RATE_LIMITED
                return self._result(
                    target, status, error=f"Workable board HTTP {response.status_code}"
                )
            data = response.json()
            if publication_observer is not None:
                # Existing native collection may proceed without proof capture,
                # but only a bounded exact JSON employer response can be retained.
                try:
                    capture_widgets = (
                        not response.history
                        and str(response.url) == f"{_ORIGIN}/api/v1/widget/accounts/{board}"
                        and response.headers.get("content-type", "").split(";")[0].strip().lower() == "application/json"
                        and "content-range" not in response.headers
                        and len(response.content) <= 2 * 1024 * 1024
                        and json.loads(response.content, object_pairs_hook=_unique_object) == data
                    )
                except (TypeError, ValueError, UnicodeError):
                    capture_widgets = False
        except httpx.RequestError:
            return self._result(
                target, CollectionStatus.NETWORK_FAILURE, error="Workable board request failed"
            )
        except ValueError:
            return self._result(
                target, CollectionStatus.PARSE_FAILURE, error="invalid Workable board JSON"
            )
        if not isinstance(data, dict) or not isinstance(data.get("jobs"), list):
            return self._result(
                target, CollectionStatus.PARSE_FAILURE, error="missing Workable jobs list"
            )
        rows = data["jobs"]
        grouped: dict[str, list[dict]] = {}
        jobs: list[Job] = []
        failures = 0
        calls = 0
        now = self.clock()
        widget_observed_at = now
        throttled = False
        for row in rows:
            if not isinstance(row, dict):
                failures += 1
                continue
            code, title = row.get("shortcode"), row.get("title")
            if (
                not isinstance(code, str)
                or _CODE.fullmatch(code) is None
                or not isinstance(title, str)
                or not title.strip()
            ):
                failures += 1
                continue
            grouped.setdefault(code, []).append(row)
        # Reserve one first attempt per potentially fresh shortcode. Only a
        # spare request may be used to recover a transient gateway error.
        fresh = {
            code: day
            for code, group in grouped.items()
            if (day := _original_day(group[0])) is not None
            and now - timedelta(hours=72) <= datetime.combine(day, time.min, UTC) <= now
        }
        # The legacy normalizer deliberately stores a conservative midnight
        # publication bound. A scoped proof consumer instead has permission
        # to read and use the exact detail instant within the same cutoff day.
        # Only one unique, exact widget row is eligible; ordinary fresh reads
        # retain their existing order and retry budget.
        cutoff = now - timedelta(hours=72)
        cutoff_day = {
            code: day
            for code, group in grouped.items()
            if capture_widgets and len(group) == 1 and code not in fresh
            and (day := _original_day(group[0])) is not None
            and day == cutoff.astimezone(UTC).date()
        }
        retried = False
        for code, group in sorted(grouped.items(), key=lambda entry: entry[0] in cutoff_day):
            row = group[0].copy()
            title = row["title"].strip()
            # The widget repeats one shortcode for each advertised location.
            # Do not re-fetch or inflate that posting. Conflicting identities or
            # publication metadata are partial, not evidence of a newer vacancy.
            keys = ("title", "created_at", "published_on", "employment_type")
            if any(any(other.get(k) != row.get(k) for k in keys) for other in group[1:]):
                failures += 1
                continue
            row["locations"] = [
                location
                for candidate in group
                if isinstance(candidate.get("locations"), list)
                for location in candidate["locations"]
            ]
            original = fresh.pop(code, None)
            # An optional cutoff-day probe cannot consume a slot intended for
            # an ordinary eligible detail. If the native limit is already met,
            # retain only the ordinary thin listing and prepare no proof.
            if original is None and calls < self.detail_budget and not throttled:
                original = cutoff_day.get(code)
            detail = None
            if original is not None:
                if throttled:
                    failures += 1
                elif calls >= self.detail_budget:
                    self.detail_budget_exhausted = True
                    failures += 1
                else:
                    calls += 1
                    try:
                        url = f"{_ORIGIN}/api/v2/accounts/{board}/jobs/{code}"
                        result = self.client.get(url, follow_redirects=False)
                        if (
                            result.status_code in {502, 504}
                            and "retry-after" not in result.headers
                            and not retried
                            and not failures
                            and calls + len(fresh) < self.detail_budget
                        ):
                            retried = True
                            calls += 1
                            result = self.client.get(url, follow_redirects=False)
                        if result.status_code != 200:
                            throttled = (
                                result.status_code in {403, 429}
                                or "retry-after" in result.headers
                            )
                            raise ValueError("incomplete Workable detail response")
                        payload = result.json()
                        if not isinstance(payload, dict) or payload.get("shortcode") != code:
                            raise ValueError("uncorrelated Workable detail")
                        if (
                            not isinstance(payload.get("title"), str)
                            or payload["title"].strip() != title
                        ):
                            raise ValueError("Workable detail title changed")
                        if (
                            payload.get("state") != "published"
                            or payload.get("isInternal") is not False
                        ):
                            raise ValueError("listing detail not explicitly public")
                        detail = payload
                        # Only unique actual rows are a publication handoff; the
                        # ordinary merged multi-location widget stays unchanged.
                        if publication_observer is not None and capture_widgets and len(group) == 1:
                            publication_observer(WorkableCollectedObservation(
                                target=target, widget_response_url=str(response.url),
                                widget_row=deepcopy(group[0]), detail_response=result,
                                widget_observed_at=widget_observed_at,
                                detail_observed_at=self.clock(),
                            ))
                    except (httpx.HTTPError, ValueError):
                        failures += 1
            job = self._normalize(target, board, code, title, row, detail, original, now)
            if self.require_employer_proof:
                job.raw_metadata = {**job.raw_metadata, "employer_publication_required": True}
            jobs.append(job)
        return self._result(
            target,
            CollectionStatus.PARTIAL if failures else CollectionStatus.SUCCESS,
            error=(
                f"{failures} listing rows incomplete; no absence-based closure"
                + ("; detail budget exhausted" if self.detail_budget_exhausted else "")
            )
            if failures
            else None,
            jobs=jobs,
            raw=len(rows),
        )

    @classmethod
    def _normalize(cls, target, board, code, title, row, detail, original, now) -> Job:
        detail = detail or {}
        content = "\n".join(
            v
            for k in ("description", "requirements", "benefits")
            if isinstance(v := detail.get(k), str)
        )
        workplace = detail.get("workplace")
        remote = (
            _WORKPLACE.get(workplace.casefold(), RemoteStatus.UNKNOWN)
            if isinstance(workplace, str)
            else RemoteStatus.UNKNOWN
        )
        if remote is RemoteStatus.REMOTE and detail.get("remote") is not True:
            remote = RemoteStatus.UNKNOWN

        def public_locations(items: object) -> tuple[list[str], set[str]]:
            texts: list[str] = []
            countries: set[str] = set()
            if not isinstance(items, list):
                return texts, countries
            for item in items:
                if not isinstance(item, dict) or item.get("hidden") is not False:
                    continue
                text = ", ".join(
                    value.strip()
                    for key in ("city", "region", "country")
                    if isinstance(value := item.get(key), str) and value.strip()
                )
                if text:
                    texts.append(text)
                code = item.get("countryCode")
                label = item.get("country")
                from_code = country_name(code) if isinstance(code, str) else None
                from_label = country_name(label) if isinstance(label, str) else None
                # Use explicit ISO identifiers, never free-text regional guesses.
                if from_code and from_label and from_code != from_label:
                    continue
                if country := from_code or from_label:
                    countries.add(country)
            return texts, countries

        texts, countries = public_locations(row.get("locations"))
        detail_locations = detail.get("locations")
        if isinstance(detail_locations, list):
            detail_texts, detail_countries = public_locations(detail_locations)
            texts = detail_texts
            countries = countries & detail_countries if countries else detail_countries
        location = "; ".join(dict.fromkeys(texts)) or None
        date_evidence = detail.get("published")
        posted = None
        if isinstance(date_evidence, str) and original is not None:
            try:
                t = datetime.fromisoformat(date_evidence)
                if t.utcoffset() is not None:
                    instant = t.astimezone(UTC)
                    if instant <= now and instant.date() == original:
                        # Keep the conservative UTC day only after verifying the instant.
                        posted = datetime.combine(original, time.min, UTC)
            except (ValueError, OverflowError):
                pass
        url = f"{_ORIGIN}/{board}/j/{code}"
        facts = {
            "board": board,
            "code": code,
            "title": title,
            "location": location,
            "workplace": remote.value,
            "created_at": row.get("created_at"),
            "published_on": row.get("published_on"),
            "date_evidence": "corroborated_created_and_publication_day"
            if posted
            else "unknown_or_republished",
            "date_precision": "utc_day" if posted else None,
            "detail_verified": bool(detail),
        }
        description = html_to_text(content)
        employment = row.get("employment_type")
        employment = _EMPLOYMENT.get(employment.casefold()) if isinstance(employment, str) else None
        base_fingerprint = content_fingerprint(
            title=title, description=description, location=location, employment_type=employment
        )
        fingerprint = hashlib.sha256(
            f"{base_fingerprint}|{remote.value}|{posted}".encode()
        ).hexdigest()
        return Job(
            id=str(uuid.uuid5(uuid.NAMESPACE_URL, f"workable:{board}:{code}")),
            source=cls.source,
            source_board_id=board,
            source_job_id=code,
            title=title,
            company=target.company,
            employer_id=target.employer_id,
            description_html=content or None,
            description_text=description,
            job_url=url,
            # The widget/detail responses prove the vacancy, not a direct
            # application URL. Export can fall back to the exact vacancy.
            canonical_url=url,
            location_text=location,
            eligible_countries=countries,
            remote_status=remote,
            posted_at=posted,
            employment_type=employment,
            content_fingerprint=fingerprint,
            raw_metadata=facts,
        )
