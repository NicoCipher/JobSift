from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, HttpUrl, ValidationError, field_validator

from job_scout.domain.models import (
    CollectionResult,
    CollectionStatus,
    EmploymentType,
    Job,
    SourceTarget,
)
from job_scout.greenhouse_identity import greenhouse_url_conflicts
from job_scout.greenhouse_pair import PAIR, official_pair
from job_scout.greenhouse_request import greenhouse_request
from job_scout.incremental_collection import IncrementalTargetState
from job_scout.incremental_funnel import greenhouse_index_revision, select_index_details
from job_scout.normalization.core import (
    canonicalize_url,
    classify_remote,
    content_fingerprint,
    html_to_text,
)
from job_scout.normalization.location import normalize_location

_BOARD_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,199}")
_DEADLINE_TIME = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])"
)




class _Location(BaseModel):
    name: str | None = None


class _Department(BaseModel):
    model_config = ConfigDict(extra="ignore")
    name: str


class _Office(BaseModel):
    model_config = ConfigDict(extra="ignore")
    name: str | None = None
    location: str | None = None


class _GreenhouseJob(BaseModel):
    model_config = ConfigDict(extra="allow")
    id: int
    title: str
    location: _Location | None = None
    absolute_url: HttpUrl
    content: str | None = None
    updated_at: datetime | None = None
    first_published: datetime | None = None
    departments: list[_Department] = Field(default_factory=list)
    offices: list[_Office] = Field(default_factory=list)
    metadata: Any = None

    @field_validator("first_published", mode="before")
    @classmethod
    def _aware_publication(cls, value: Any) -> datetime | None:
        if not isinstance(value, str):
            return None
        try:
            stamp = datetime.fromisoformat(value)
        except ValueError:
            return None
        return stamp if stamp.utcoffset() is not None else None


class _Payload(BaseModel):
    jobs: list[Any]


class GreenhouseCollector:
    source = "greenhouse"
    base_url = "https://boards-api.greenhouse.io/v1/boards"
    # Match the existing 72-hour delivery gate, including the boundary.
    incremental_overlap = timedelta(hours=72)

    def __init__(
        self,
        client: httpx.Client | None = None,
        *,
        incremental_states: list[IncrementalTargetState] | None = None,
        incremental_detail_limit: int = 200,
        capture_detail_deadline: bool = False,
    ) -> None:
        if incremental_detail_limit < 1:
            raise ValueError("incremental_detail_limit must be at least 1")
        self.client = client or httpx.Client(
            timeout=httpx.Timeout(15.0),
            headers={"User-Agent": "JobSift/0.1 (+https://github.com/NicoCipher/JobSift)"},
            transport=httpx.HTTPTransport(retries=2),
        )
        self.list_only_boards: frozenset[str] = frozenset()
        self.incremental_detail_limit = incremental_detail_limit
        self.capture_detail_deadline = capture_detail_deadline
        self.incremental_states = {
            state.board_id.casefold(): state
            for state in (incremental_states or [])
            if state.source == self.source
        }
        self.incremental_enabled = incremental_states is not None
        self.last_counts: dict[str, int] = {}
        self.last_retained_revisions: dict[str, str] = {}

    def _get(self, url: str, **kwargs: Any) -> httpx.Response:
        return greenhouse_request(
            "GET", url, kwargs, lambda: self.client.get(url, **kwargs), greenhouse_only=True,
        )

    def collect(self, target: SourceTarget) -> CollectionResult:
        self.last_retained_revisions = {}
        board = target.board_id.strip()
        url = f"{self.base_url}/{board}/jobs"
        state = self.incremental_states.get(board.casefold()) if self.incremental_enabled else None
        known_ids = set(state.known_source_job_ids) if state is not None else set()
        active_posted = (
            state.active_posted_at_by_source_job_id if state is not None else {}
        )
        self.last_counts = {
            "raw_received": 0,
            "normalized": 0,
            "detail_requests": 0,
            "detail_budget_used": 0,
            "incremental_known_ids": len(known_ids),
            "incremental_new_ids": 0,
            "reused_posted_at": 0,
            "suppressed_known_stale": 0,
            "suppressed_known_unknown_age": 0,
            "detail_deferred": 0,
            "vanished": 0,
            "quarantined": 0,
            "http_requests": 0,
            "http_body_bytes": 0,
        }
        try:
            if (
                state is not None and state.provider_revisions
                and board not in self.list_only_boards and not self.capture_detail_deadline
            ):
                light = self._collect_light_index(target, url, state)
                if light is not None:
                    return light
            if board in self.list_only_boards:
                # A reclaimed invalid board cost one GET. No retries, redirects or detail calls.
                with httpx.Client(
                    timeout=15, headers=self.client.headers, transport=httpx.HTTPTransport(retries=0)
                ) as client:
                    response = greenhouse_request(
                        "GET", url, {"params": {"content": "true"}},
                        lambda: client.get(url, params={"content": "true"}), greenhouse_only=True,
                    )
            else:
                response = self._get(url, params={"content": "true"})
            self.last_counts["http_requests"] += 1
            self.last_counts["http_body_bytes"] += len(response.content)
            if board in self.list_only_boards and response.status_code == 206:
                return self._failure(target, CollectionStatus.PROVIDER_ERROR, "incomplete index")
            if response.status_code == 404:
                return self._failure(target, CollectionStatus.INVALID_TARGET, "board not found")
            if response.status_code == 429:
                return self._failure(
                    target, CollectionStatus.RATE_LIMITED, "provider rate limited request"
                )
            if response.status_code == 403:
                throttled = "retry-after" in {key.casefold() for key in response.headers} or any(
                    marker in response.text.casefold() for marker in ("rate limit", "throttle")
                )
                status = CollectionStatus.RATE_LIMITED if throttled else CollectionStatus.FORBIDDEN
                return self._failure(target, status, "HTTP 403")
            if response.status_code == 401:
                return self._failure(
                    target, CollectionStatus.AUTHENTICATION_FAILURE, f"HTTP {response.status_code}"
                )
            if response.status_code >= 500:
                return self._failure(
                    target, CollectionStatus.PROVIDER_ERROR, f"HTTP {response.status_code}"
                )
            response.raise_for_status()
            if response.status_code != 200:
                return self._failure(target, CollectionStatus.PROVIDER_ERROR, f"HTTP {response.status_code}")
            raw = response.json()
            payload = _Payload.model_validate(raw)
            meta = raw.get("meta")
            total = meta.get("total") if isinstance(meta, dict) else None
            ids = {row.get("id") for row in payload.jobs if isinstance(row, dict) and type(row.get("id")) is int}
            self.last_counts["raw_received"] = len(payload.jobs)
            jobs: list[Job] = []
            errors: list[str] = []
            terminal_status: CollectionStatus | None = None
            for index, raw_job in enumerate(payload.jobs):
                try:
                    item = _GreenhouseJob.model_validate(raw_job)
                    source_job_id = str(item.id)
                    if state is None:
                        jobs.append(self._normalize(item, target))
                        continue

                    self._validate_hosted_coordinates(item, board)
                    previous_posted_at = active_posted.get(source_job_id)
                    if (
                        item.first_published is None and raw_job.get("first_published") is None
                        and previous_posted_at is not None and previous_posted_at.utcoffset() is not None
                    ):
                        item = item.model_copy(update={"first_published": previous_posted_at})
                        self.last_counts["reused_posted_at"] += 1

                    if item.first_published is not None:
                        if (
                            source_job_id in known_ids
                            and self._outside_incremental_overlap(item.first_published)
                        ):
                            self.last_counts["suppressed_known_stale"] += 1
                            continue
                        jobs.append(self._normalize(item, target))
                        continue

                    if source_job_id in known_ids and raw_job.get("first_published") is not None:
                        # Explicit offsetless publication is never recovered from stale
                        # history. Keep the observed identity, but record unknown age.
                        jobs.append(self._normalize(item, target))
                        continue

                    if source_job_id in known_ids:
                        self.last_counts["suppressed_known_unknown_age"] += 1
                        continue

                    self.last_counts["incremental_new_ids"] += 1
                    if (
                        board in self.list_only_boards
                        or self.last_counts["detail_budget_used"] >= self.incremental_detail_limit
                    ):
                        self.last_counts["detail_deferred"] += 1
                        continue

                    self.last_counts["detail_requests"] += 1
                    detail_response = self._get(f"{url}/{item.id}")
                    self.last_counts["http_requests"] += 1
                    self.last_counts["http_body_bytes"] += len(detail_response.content)
                    if detail_response.status_code in {404, 410}:
                        # Vanished postings are terminal evidence for this index row.
                        # They must not consume the hydration cap, otherwise a run can
                        # retry the same leading 404/410 rows forever and never reach
                        # later unseen postings.
                        self.last_counts["vanished"] += 1
                        continue

                    self.last_counts["detail_budget_used"] += 1
                    if detail_response.status_code == 429:
                        errors.append(f"detail[{item.id}] HTTP 429")
                        terminal_status = CollectionStatus.RATE_LIMITED
                        break
                    if detail_response.status_code == 401:
                        errors.append(f"detail[{item.id}] HTTP 401")
                        terminal_status = CollectionStatus.AUTHENTICATION_FAILURE
                        break
                    if detail_response.status_code == 403:
                        throttled = "retry-after" in {
                            key.casefold() for key in detail_response.headers
                        } or any(
                            marker in detail_response.text.casefold()
                            for marker in ("rate limit", "throttle")
                        )
                        errors.append(f"detail[{item.id}] HTTP 403")
                        terminal_status = (
                            CollectionStatus.RATE_LIMITED
                            if throttled
                            else CollectionStatus.FORBIDDEN
                        )
                        break
                    if detail_response.status_code >= 500:
                        errors.append(
                            f"detail[{item.id}] HTTP {detail_response.status_code}"
                        )
                        terminal_status = CollectionStatus.PROVIDER_ERROR
                        break
                    if 400 <= detail_response.status_code < 500:
                        # Permanent per-row client errors are terminal for this
                        # posting, not for the whole board. Persist its valid index
                        # identity with unknown age so freshness still fails closed
                        # and the next incremental retry advances past it.
                        placeholder = self._normalize(item, target)
                        placeholder.raw_metadata["incremental_detail_quarantined"] = (
                            f"HTTP {detail_response.status_code}"
                        )
                        jobs.append(placeholder)
                        errors.append(
                            f"detail[{item.id}] HTTP {detail_response.status_code}"
                        )
                        self.last_counts["quarantined"] += 1
                        continue
                    detail_response.raise_for_status()
                    try:
                        detail_payload = detail_response.json()
                        detail = _GreenhouseJob.model_validate(detail_payload)
                        if detail.id != item.id:
                            raise ValueError(
                                "hydrated posting id does not match indexed posting"
                            )
                        self._validate_hosted_coordinates(detail, board)
                    except (ValueError, ValidationError) as exc:
                        # A provider row that consistently returns HTTP 200 but an
                        # unusable detail payload is terminal for freshness
                        # hydration. Persist the valid index identity with unknown
                        # age so downstream freshness still fails closed and the
                        # next incremental retry can advance past this row.
                        placeholder = self._normalize(item, target)
                        placeholder.raw_metadata["incremental_detail_quarantined"] = (
                            type(exc).__name__
                        )
                        jobs.append(placeholder)
                        errors.append(f"detail[{item.id}] rejected: {exc}")
                        self.last_counts["quarantined"] += 1
                        continue
                    job = self._normalize(detail, target)
                    if self.capture_detail_deadline is True:
                        evidence = self._detail_deadline(detail_response, detail_payload, board, item.id)
                        if evidence is not None:
                            job.raw_metadata["greenhouse_detail_application_deadline"] = evidence
                    jobs.append(job)
                except (httpx.TimeoutException, httpx.NetworkError) as exc:
                    errors.append(f"detail job[{index}] failed: {type(exc).__name__}")
                    terminal_status = CollectionStatus.NETWORK_FAILURE
                    break
                except (ValueError, ValidationError) as exc:
                    errors.append(f"job[{index}] rejected: {exc}")
                    self.last_counts["quarantined"] += 1
                except httpx.HTTPStatusError as exc:
                    errors.append(f"detail job[{index}] HTTP {exc.response.status_code}")
                    terminal_status = CollectionStatus.PROVIDER_ERROR
                    break
            if self.last_counts["detail_deferred"]:
                errors.append(
                    "incremental detail hydration cap reached; deferred unseen postings"
                )
            if not errors and not self.last_counts["vanished"] and type(total) is int and total == len(payload.jobs) == len(ids):
                self.last_counts["full_board_payload"] = 1
            self.last_counts["normalized"] = len(jobs)
            return CollectionResult(
                source=self.source,
                target=target,
                status=(
                    terminal_status
                    if terminal_status is not None and not jobs
                    else CollectionStatus.PARTIAL
                    if errors
                    else CollectionStatus.SUCCESS
                ),
                jobs=jobs,
                errors=errors,
                raw_postings_received=len(payload.jobs),
            )
        except (httpx.TimeoutException, httpx.NetworkError) as exc:
            return self._failure(target, CollectionStatus.NETWORK_FAILURE, type(exc).__name__)
        except (ValueError, ValidationError) as exc:
            return self._failure(target, CollectionStatus.PARSE_FAILURE, str(exc))
        except httpx.HTTPStatusError as exc:
            return self._failure(
                target, CollectionStatus.PROVIDER_ERROR, f"HTTP {exc.response.status_code}"
            )

    @staticmethod
    def _revision(item: _GreenhouseJob) -> str | None:
        return greenhouse_index_revision(
            item.updated_at, item.title, item.location.name if item.location else None,
            str(item.absolute_url),
        )

    def _collect_light_index(
        self, target: SourceTarget, url: str, state: IncrementalTargetState,
    ) -> CollectionResult | None:
        """Use the public description-free index on a warm, low-churn board."""
        response = self._get(url, params={"content": "false"})
        self.last_counts["http_requests"] += 1
        self.last_counts["http_body_bytes"] += len(response.content)
        # Do not retry via the alternate representation to work around a
        # provider denial, partial response, or throttling.
        if response.status_code != 200:
            status = {
                404: CollectionStatus.INVALID_TARGET,
                401: CollectionStatus.AUTHENTICATION_FAILURE,
                403: CollectionStatus.RATE_LIMITED if "retry-after" in response.headers else CollectionStatus.FORBIDDEN,
                429: CollectionStatus.RATE_LIMITED,
            }.get(response.status_code, CollectionStatus.PROVIDER_ERROR)
            return self._failure(target, status, f"lightweight index HTTP {response.status_code}")

        try:
            raw = response.json()
            payload = _Payload.model_validate(raw)
            total = raw.get("meta", {}).get("total")
            items = [_GreenhouseJob.model_validate(row) for row in payload.jobs]
            indexed = {item.id: item for item in items}
            explicitly_invalid_pub = {
                item.id for row, item in zip(payload.jobs, items, strict=True)
                if row.get("first_published") is not None and item.first_published is None
            }
        except (AttributeError, ValueError, ValidationError):
            return None
        if type(total) is not int or total != len(indexed) or total != len(payload.jobs):
            # A missing/duplicate/paginated list cannot close any posting.
            return None
        try:
            for item in indexed.values():
                self._validate_hosted_coordinates(item, target.board_id.strip())
        except ValueError as exc:
            return self._failure(target, CollectionStatus.PARSE_FAILURE, f"lightweight index rejected: {exc}")
        board = target.board_id
        # A fresh exact light index may be used as board-health evidence.
        # This marker never changes collection, retention or closure behavior.
        health_exact = (
            _BOARD_TOKEN.fullmatch(board) is not None
            and response.request.method == "GET"
            and response.url == httpx.URL(
                f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs", params={"content": "false"},
            )
            and not response.history and "content-range" not in response.headers
            and total > 0
            and all(type(row.get("id")) is int and row["id"] > 0 for row in payload.jobs)
        )
        known = set(state.known_source_job_ids)
        stale = {
            str(pid) for pid, item in indexed.items()
            if str(pid) in known and item.first_published is not None
            and self._outside_incremental_overlap(item.first_published)
        }
        revisions = {str(pid): self._revision(item) for pid, item in indexed.items() if str(pid) not in stale}
        # An entirely date-less index cannot reuse even the revisions for
        # already proven postings. If today's probe already has to fall back
        # before any detail, remember that incompatibility for the next run.
        known_revision_without_publication = (
            bool(indexed) and all(item.first_published is None for item in indexed.values())
            and any(
                token and state.provider_revisions.get(pid) == token
                and pid in state.active_posted_at_by_source_job_id
                for pid, token in revisions.items()
            )
        )
        # A conflicting publication token takes precedence over a matching edit signal.
        for pid, item in indexed.items():
            if str(pid) in stale:
                continue
            claimed = state.active_posted_at_by_source_job_id.get(str(pid))
            if item.first_published is None or item.first_published != claimed:
                revisions[str(pid)] = None
        details, retained = select_index_details(self.source, revisions, state.provider_revisions)
        # One bulk response is cheaper than a detail-request storm. Keep the
        # original path on high-churn or incompletely seeded boards.
        if len(details) > min(8, self.incremental_detail_limit, max(1, total // 4)):
            if known_revision_without_publication:
                self.last_counts["lightweight_pub_miss"] = 1
            return None
        missed = state.lightweight_detail_shape_miss_at
        now = datetime.now(UTC)
        if details and missed is not None and now - timedelta(hours=24) < missed <= now:
            # The exact detail API previously omitted matching evidence. Keep
            # cheap unchanged-index reads but bypass known futile details when
            # a changed row would require full normalization.
            self.last_counts["lightweight_detail_shape_backoff"] = 1
            return None
        jobs: list[Job] = []
        for pid in details:
            response = self._get(f"{url}/{pid}")
            self.last_counts["http_requests"] += 1
            self.last_counts["http_body_bytes"] += len(response.content)
            self.last_counts["detail_requests"] += 1
            if response.status_code != 200:
                status = {
                    401: CollectionStatus.AUTHENTICATION_FAILURE,
                    403: CollectionStatus.RATE_LIMITED if "retry-after" in response.headers else CollectionStatus.FORBIDDEN,
                    429: CollectionStatus.RATE_LIMITED,
                }.get(response.status_code, CollectionStatus.PROVIDER_ERROR)
                return self._failure(target, status, f"lightweight detail HTTP {response.status_code}")
            try:
                raw_detail = response.json()
                detail = _GreenhouseJob.model_validate(raw_detail)
                index = indexed[int(pid)]
                if not {"content", "departments", "offices", "metadata"}.issubset(detail.model_fields_set):
                    # The public detail API need not disclose office/department
                    # evidence. Preserve full normalization in that case.
                    # Only a bound, well-dated exact row establishes the shape
                    # incompatibility, not an ambiguous or contradicted reply.
                    index_revision = self._revision(index)
                    if (
                        response.url == httpx.URL(f"{url}/{pid}") and not response.history
                        and detail.id == index.id and detail.absolute_url == index.absolute_url
                        and index_revision is not None and self._revision(detail) == index_revision
                        and index.first_published is not None
                        and detail.first_published == index.first_published
                    ):
                        self.last_counts["lightweight_detail_shape_miss"] = 1
                    return None
                if (
                    detail.id != index.id or detail.absolute_url != index.absolute_url
                    or self._revision(detail) != self._revision(index)
                    or (index.first_published is not None and detail.first_published != index.first_published)
                ):
                    raise ValueError("detail changed during index read")
                prior = state.active_posted_at_by_source_job_id.get(pid)
                if (
                    detail.first_published is None and prior is not None and prior.utcoffset() is not None
                    and raw_detail.get("first_published") is None and int(pid) not in explicitly_invalid_pub
                ):
                    detail = detail.model_copy(update={"first_published": prior})
                jobs.append(self._normalize(detail, target))
            except (ValueError, ValidationError) as exc:
                return self._failure(target, CollectionStatus.PARSE_FAILURE, f"lightweight detail rejected: {exc}")
        self.last_retained_revisions = retained
        self.last_counts.update(
            raw_received=total, normalized=len(jobs), lightweight_index=1,
            suppressed_known_stale=len(stale),
        )
        if (
            health_exact and self.last_counts["http_requests"] == 1
            and self.last_counts["detail_requests"] == 0
            and not details and not jobs and total == len(retained) + len(stale)
        ):
            self.last_counts["greenhouse_health_light_full_200"] = 1
        return CollectionResult(
            source=self.source, target=target, status=CollectionStatus.SUCCESS,
            raw_postings_received=total, jobs=jobs,
        )

    @staticmethod
    def _detail_deadline(
        response: httpx.Response, payload: dict[str, Any], board: str, post_id: int
    ) -> dict[str, str] | None:
        # The public jobs index does not establish a deadline. Do not trust
        # redirects, provider-supplied application URLs, or any other board.
        if (
            not _BOARD_TOKEN.fullmatch(board)
            or post_id < 1
            or type(payload.get("id")) is not int
            or payload["id"] != post_id
            or response.status_code != 200
            or response.history
            or response.request.method != "GET"
            or response.url != httpx.URL(
                f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs/{post_id}"
            )
        ):
            return None
        value = payload.get("application_deadline")
        if (
            not isinstance(value, str)
            or not _DEADLINE_TIME.fullmatch(value)
            or value.endswith("-00:00")
        ):
            return None
        try:
            deadline = datetime.fromisoformat(value).astimezone(UTC)
        except (ValueError, OverflowError):
            return None
        return {
            "board": board,
            "post_id": str(post_id),
            "deadline_utc": deadline.isoformat(),
        }

    @classmethod
    def _outside_incremental_overlap(cls, posted_at: datetime) -> bool:
        if posted_at.tzinfo is None:
            return False
        return datetime.now(UTC) - posted_at.astimezone(UTC) > cls.incremental_overlap

    def _failure(
        self, target: SourceTarget, status: CollectionStatus, message: str
    ) -> CollectionResult:
        return CollectionResult(source=self.source, target=target, status=status, errors=[message])

    @staticmethod
    def _validate_hosted_coordinates(item: _GreenhouseJob, board: str) -> None:
        if greenhouse_url_conflicts(str(item.absolute_url), board, item.id):
            raise ValueError("Greenhouse hosted URL posting mismatch")

    def _normalize(self, item: _GreenhouseJob, target: SourceTarget) -> Job:
        self._validate_hosted_coordinates(item, target.board_id.strip())
        text = html_to_text(item.content)
        canonical = canonicalize_url(str(item.absolute_url))
        location = item.location.name if item.location else None
        office_names = [office.name for office in item.offices if office.name]
        office_locations = [office.location for office in item.offices if office.location]
        normalized_location = normalize_location(location, office_locations)
        employment_type, employment_evidence = self._employment_type_from_metadata(item.metadata)
        location_evidence = " | ".join(
            value for value in [location, *office_names, *office_locations] if value
        )
        raw_metadata = {
            "job_id": item.id,
            "board_token": target.board_id,
            "company": target.company,
            "employer_id": target.employer_id,
            "location": location,
            "departments": [department.name for department in item.departments],
            "offices": office_names,
            "office_locations": office_locations,
            "updated_at": item.updated_at.isoformat() if item.updated_at else None,
            "first_published": item.first_published.isoformat() if item.first_published else None,
            "absolute_url": str(item.absolute_url),
            "employment_type_evidence": employment_evidence,
        }
        extra = item.model_extra or {}
        pair = official_pair(extra.get("internal_job_id"), extra.get("requisition_id"))
        official = urlsplit(str(item.absolute_url))
        if (pair is not None and official.scheme == "https" and official.netloc in {"boards.greenhouse.io", "job-boards.greenhouse.io"}
                and official.path.rstrip("/") == f"/{target.board_id}/jobs/{item.id}"
                and not official.fragment):
            raw_metadata[PAIR] = pair
        return Job(
            id=str(uuid.uuid5(uuid.NAMESPACE_URL, f"greenhouse:{target.board_id}:{item.id}")),
            source=self.source,
            source_job_id=str(item.id),
            source_board_id=target.board_id,
            title=item.title,
            company=target.company,
            employer_id=target.employer_id,
            description_text=text,
            description_html=item.content,
            job_url=canonical,
            canonical_url=canonical,
            location_text=location,
            country=normalized_location.country,
            eligible_countries=set(normalized_location.countries),
            region=normalized_location.region,
            city=normalized_location.city,
            remote_status=classify_remote(location, text, office_names, office_locations),
            employment_type=employment_type,
            department=item.departments[0].name if item.departments else None,
            offices=office_names,
            posted_at=item.first_published,
            updated_at=item.updated_at,
            content_fingerprint=content_fingerprint(
                title=item.title,
                description=text,
                location=location_evidence or None,
                employment_type=employment_type,
            ),
            raw_metadata=raw_metadata,
        )

    @staticmethod
    def _employment_type_from_metadata(
        metadata: Any,
    ) -> tuple[EmploymentType | None, dict[str, str] | None]:
        if not isinstance(metadata, list):
            return None, None
        mapping = {
            "full time": EmploymentType.FULL_TIME,
            "part time": EmploymentType.PART_TIME,
            "contract": EmploymentType.CONTRACT,
            "temporary": EmploymentType.TEMPORARY,
            "internship": EmploymentType.INTERNSHIP,
            "freelance": EmploymentType.FREELANCE,
        }
        for field in metadata:
            if not isinstance(field, dict):
                continue
            name = re.sub(r"[_-]+", " ", str(field.get("name") or "")).casefold().strip()
            if name != "employment type":
                continue
            value = field.get("value")
            if not isinstance(value, str):
                return None, None
            normalized = re.sub(r"[_-]+", " ", value).casefold().strip()
            employment_type = mapping.get(normalized)
            if employment_type:
                return employment_type, {"field": str(field["name"]), "value": value}
        return None, None
