"""Public Lever postings collector backed by the validated list API only."""

from __future__ import annotations

import hashlib
import json
import re
import time
import uuid
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote, unquote, urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, HttpUrl, ValidationError

from job_scout.domain.models import (
    CollectionResult,
    CollectionStatus,
    EmploymentType,
    Job,
    LeverTargetConfig,
    RemoteStatus,
    SourceTarget,
)
from job_scout.incremental_funnel import matches_board_not_modified, strong_board_etag
from job_scout.matching.attendance import (
    _LEVER_PUBLIC_HOSTS,
    LEVER_PUBLIC_ATTENDANCE_KEY,
    exact_lever_public_posting,
    lever_public_requirements_show_attendance,
)
from job_scout.normalization.core import canonicalize_url, html_to_text
from job_scout.normalization.country_codes import COUNTRY_CODES
from job_scout.normalization.location import normalize_location

PAGE_LIMIT = 50
RETRIES = 2
USER_AGENT = "JobSift/0.1 (+https://github.com/NicoCipher/JobSift)"
_API_HOSTS = {
    "global": "https://api.lever.co",
    "eu": "https://api.eu.lever.co",
}
_WORKPLACE_TYPES = {
    "remote": RemoteStatus.REMOTE,
    "hybrid": RemoteStatus.HYBRID,
    "onsite": RemoteStatus.ONSITE,
}
_EMPLOYMENT_TYPES = {
    "full time": EmploymentType.FULL_TIME,
    "part time": EmploymentType.PART_TIME,
    "contract": EmploymentType.CONTRACT,
    "temporary": EmploymentType.TEMPORARY,
    "internship": EmploymentType.INTERNSHIP,
    "freelance": EmploymentType.FREELANCE,
}


class _Categories(BaseModel):
    model_config = ConfigDict(extra="ignore")

    location: str | None = None
    allLocations: list[str] = Field(default_factory=list)
    commitment: str | None = None
    team: str | None = None
    department: str | None = None


class _LeverJob(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: Any = None
    text: str
    hostedUrl: HttpUrl
    applyUrl: HttpUrl
    categories: _Categories = Field(default_factory=_Categories)
    country: str | None = None
    workplaceType: str | None = None
    description: str | None = None
    descriptionPlain: str | None = None
    descriptionBodyPlain: str | None = None
    createdAt: Any = None
    salaryRange: Any = None
    lists: Any = None


class LeverCollector:
    """Collect one explicit Lever instance/site using public list pages.

    The contract validation found no additional normalization evidence in the
    per-posting endpoint, so this collector intentionally makes no detail
    calls.
    """

    source = "lever"

    def __init__(self, client: httpx.Client | None = None, *, delay: float = 0.5) -> None:
        self.client = client or httpx.Client(
            timeout=httpx.Timeout(20.0),
            headers={"Accept": "application/json", "User-Agent": USER_AGENT},
            transport=httpx.HTTPTransport(retries=RETRIES),
        )
        self.delay = delay
        self.last_counts: dict[str, int | str] = {}
        self.board_etags: dict[str, str] = {}

    def collect(self, target: SourceTarget) -> CollectionResult:
        self.last_counts = {"pages": 0, "received": 0, "normalized": 0, "quarantined": 0}
        config, configuration_error = self._configuration(target)
        if configuration_error:
            return self._failure(target, CollectionStatus.INVALID_TARGET, configuration_error)
        assert config is not None

        jobs: list[Job] = []
        errors: list[str] = []
        signatures: set[str] = set()
        provider_ids: set[str] = set()
        offset = 0
        etag = strong_board_etag(self.board_etags.get(config.board_id))
        try:
            while True:
                response = self._request_page(config, offset)
                expected_url = httpx.URL(self._base(config), params=self._page_query(offset))
                if offset == 0 and matches_board_not_modified(response, expected_url, etag):
                    self.last_counts["board_not_modified_etag"] = etag
                    return CollectionResult(source=self.source, target=target, status=CollectionStatus.SUCCESS, raw_postings_received=0)
                if response.status_code == 404:
                    return self._failure(target, CollectionStatus.INVALID_TARGET, "HTTP 404")
                if response.status_code == 401:
                    return self._failure(
                        target, CollectionStatus.AUTHENTICATION_FAILURE, "HTTP 401"
                    )
                if response.status_code == 403:
                    throttled = "retry-after" in response.headers or any(
                        marker in response.text.casefold() for marker in ("rate limit", "throttle")
                    )
                    return self._failure(
                        target,
                        CollectionStatus.RATE_LIMITED if throttled else CollectionStatus.FORBIDDEN,
                        "HTTP 403",
                    )
                if response.status_code == 429:
                    return self._failure(target, CollectionStatus.RATE_LIMITED, "HTTP 429")
                response.raise_for_status()
                if response.status_code != 200:
                    return self._failure(target, CollectionStatus.PROVIDER_ERROR, f"HTTP {response.status_code}")
                try:
                    page = response.json()
                except ValueError as exc:
                    return self._failure(target, CollectionStatus.PARSE_FAILURE, type(exc).__name__)
                if not isinstance(page, list):
                    return self._failure(
                        target, CollectionStatus.PARSE_FAILURE, "top-level payload is not a list"
                    )

                signature = self._page_signature(page)
                if signature in signatures:
                    errors.append(f"offset {offset}: repeated page signature")
                    break
                signatures.add(signature)
                self.last_counts["pages"] = int(self.last_counts["pages"]) + 1
                self.last_counts["received"] = int(self.last_counts["received"]) + len(page)

                for index, raw in enumerate(page):
                    try:
                        job = self._normalize(_LeverJob.model_validate(raw), target, config)
                        if job.source_job_id in provider_ids:
                            raise ValueError("duplicate provider id in board response")
                        provider_ids.add(job.source_job_id)
                        jobs.append(job)
                    except (ValueError, ValidationError) as exc:
                        errors.append(f"offset {offset} job[{index}] rejected: {exc}")

                if len(page) < PAGE_LIMIT:
                    current = strong_board_etag(response.headers.get("etag"))
                    if offset == 0 and current and not errors and not response.history and response.url == expected_url:
                        self.last_counts["full_board_etag"] = current
                    break
                offset += PAGE_LIMIT
                self._pause(1)
        except httpx.RequestError as exc:
            return self._failure(target, CollectionStatus.NETWORK_FAILURE, type(exc).__name__)
        except httpx.HTTPStatusError as exc:
            return self._failure(
                target, CollectionStatus.PROVIDER_ERROR, f"HTTP {exc.response.status_code}"
            )

        self.last_counts.update(normalized=len(jobs), quarantined=len(errors))
        return CollectionResult(
            source=self.source,
            target=target,
            status=CollectionStatus.PARTIAL if errors else CollectionStatus.SUCCESS,
            jobs=jobs,
            errors=errors,
            raw_postings_received=int(self.last_counts["received"]),
        )

    def _configuration(self, target: SourceTarget) -> tuple[LeverTargetConfig | None, str | None]:
        config = target.lever
        if config is None:
            return None, "Lever requires explicit instance and site configuration"
        if target.board_id != config.board_id:
            return None, "board_id must equal explicit Lever instance:site configuration"
        return config, None

    @staticmethod
    def _base(config: LeverTargetConfig) -> str:
        return f"{_API_HOSTS[config.instance]}/v0/postings/{quote(config.site, safe='')}"

    @staticmethod
    def _page_query(offset: int) -> dict[str, str | int]:
        return {"mode": "json", "skip": offset, "limit": PAGE_LIMIT}

    def _request_page(self, config: LeverTargetConfig, offset: int) -> httpx.Response:
        etag = strong_board_etag(self.board_etags.get(config.board_id)) if offset == 0 else None
        for attempt in range(RETRIES + 1):
            self.last_counts["http_requests"] = int(self.last_counts.get("http_requests", 0)) + 1
            try:
                response = self.client.get(
                    self._base(config),
                    params=self._page_query(offset), follow_redirects=False,
                    **({"headers": {"If-None-Match": etag}} if etag is not None else {}),
                )
            except httpx.RequestError:
                if attempt == RETRIES:
                    raise
                self._pause(attempt + 1)
                continue
            self.last_counts["http_body_bytes"] = int(self.last_counts.get("http_body_bytes", 0)) + len(response.content)
            if response.status_code == 429 or response.status_code >= 500:
                if attempt == RETRIES:
                    return response
                self._pause(attempt + 1)
                continue
            return response
        raise AssertionError("unreachable")

    def _pause(self, multiplier: int) -> None:
        if self.delay > 0:
            time.sleep(self.delay * multiplier)

    @staticmethod
    def _page_signature(page: list[Any]) -> str:
        return hashlib.sha256(
            json.dumps(page, sort_keys=True, separators=(",", ":"), default=str).encode()
        ).hexdigest()

    @staticmethod
    def _hosted_link_matches(url: str, config: LeverTargetConfig, provider_id: str) -> bool | None:
        """Recognized official UUID coordinates only; opaque employer URLs stay unknown."""
        try:
            expected = uuid.UUID(provider_id)
        except ValueError:
            return None
        if not expected.int or str(expected) != provider_id.casefold():
            return None
        parsed = urlsplit(url)
        if parsed.hostname not in _LEVER_PUBLIC_HOSTS.values():
            return None
        parts = [unquote(part) for part in parsed.path.strip("/").split("/")]
        if len(parts) not in {2, 3} or (len(parts) == 3 and parts[2] != "apply"):
            return None
        try:
            actual = uuid.UUID(parts[1])
        except ValueError:
            return None
        if not actual.int or str(actual) != parts[1].casefold():
            return None
        if (parsed.hostname != _LEVER_PUBLIC_HOSTS[config.instance]
            or parts[0] != config.site or actual != expected):
            return False
        if (parsed.scheme != "https" or parsed.port not in {None, 443}
            or parsed.username is not None or parsed.password is not None):
            return None
        return True

    def _normalize(self, item: _LeverJob, target: SourceTarget, config: LeverTargetConfig) -> Job:
        provider_id = self._provider_id(item.id)
        description = self._description(item)
        location_values = self._locations(item.categories)
        location = "; ".join(location_values) or None
        normalized_location = normalize_location(location, location_values)
        countries = self._countries(item.country, normalized_location.countries)
        employment_type = self._employment_type(item.categories.commitment)
        remote_status = _WORKPLACE_TYPES.get(
            (item.workplaceType or "").strip().casefold(), RemoteStatus.UNKNOWN
        )
        hosted_match = self._hosted_link_matches(str(item.hostedUrl), config, provider_id)
        apply_match = self._hosted_link_matches(str(item.applyUrl), config, provider_id)
        if hosted_match is False or (apply_match is False and hosted_match is not True):
            raise ValueError("Lever URL contradicts the requested posting identity")
        job_url = canonicalize_url(str(item.hostedUrl))
        apply_url = None if apply_match is False else canonicalize_url(str(item.applyUrl))
        raw_metadata = {
            "instance": config.instance,
            "site": config.site,
            "provider_id": provider_id,
            "board_token": target.board_id,
            "company": target.company,
            "employer_id": target.employer_id,
            "location": item.categories.location,
            "allLocations": item.categories.allLocations,
            "country": item.country,
            "workplaceType": item.workplaceType,
            "commitment": item.categories.commitment,
            "team": item.categories.team,
            "department": item.categories.department,
            "hostedUrl": str(item.hostedUrl),
            "applyUrl": str(item.applyUrl),
            "createdAt": item.createdAt,
            "salaryRange": item.salaryRange,
        }
        if (
            exact_lever_public_posting(
                config.board_id, provider_id, str(item.hostedUrl), str(item.applyUrl)
            )
            and lever_public_requirements_show_attendance(item.lists)
        ):
            # Keep only a bound negative signal; leave description/matching
            # features and provider date semantics unchanged.
            raw_metadata[LEVER_PUBLIC_ATTENDANCE_KEY] = True
        fingerprint = hashlib.sha256(
            json.dumps(
                {
                    "source_facts": raw_metadata,
                    "title": item.text,
                    "description": description,
                    "countries": sorted(countries),
                    "remote": remote_status.value,
                },
                sort_keys=True,
                default=str,
            ).encode()
        ).hexdigest()
        return Job(
            id=str(
                uuid.uuid5(
                    uuid.NAMESPACE_URL, f"lever:{config.instance}:{config.site}:{provider_id}"
                )
            ),
            source=self.source,
            source_job_id=provider_id,
            source_board_id=config.board_id,
            title=item.text,
            company=target.company,
            employer_id=target.employer_id,
            description_text=description,
            description_html=item.description,
            job_url=job_url,
            apply_url=apply_url,
            canonical_url=job_url,
            location_text=location,
            country=next(iter(countries)) if len(countries) == 1 else None,
            eligible_countries=countries,
            region=normalized_location.region,
            city=normalized_location.city,
            remote_status=remote_status,
            employment_type=employment_type,
            department=item.categories.department,
            offices=location_values,
            posted_at=self._created_at(item.createdAt),
            updated_at=None,
            content_fingerprint=fingerprint,
            raw_metadata=raw_metadata,
        )

    @staticmethod
    def _created_at(value: Any) -> datetime | None:
        if isinstance(value, bool):
            return None
        if isinstance(value, str):
            if not value.isdigit():
                return None
            value = int(value)
        if not isinstance(value, (int, float)):
            return None
        # Lever's public postings contract exposes createdAt as Unix epoch milliseconds.
        if value < 946684800000 or value > 4102444800000:
            return None
        return datetime.fromtimestamp(value / 1000, tz=UTC)

    @staticmethod
    def _provider_id(value: Any) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValueError("provider id is missing")
        return value.strip()

    @staticmethod
    def _description(item: _LeverJob) -> str | None:
        for value in (item.descriptionPlain, item.descriptionBodyPlain):
            if value and value.strip():
                return value.strip()
        return html_to_text(item.description)

    @staticmethod
    def _locations(categories: _Categories) -> list[str]:
        values = [categories.location, *categories.allLocations]
        return list(dict.fromkeys(value.strip() for value in values if value and value.strip()))

    @staticmethod
    def _countries(country: str | None, inferred: set[str] | frozenset[str]) -> set[str]:
        if country and country.strip():
            # Lever's structured field is an ISO alpha-2 country code. Use
            # the shared table rather than a small historical allowlist;
            # retain unknown and malformed codes as unknown, and do not
            # fall back to contradictory unstructured location labels. The
            # shared UK/USA aliases are not ISO alpha-2 codes.
            code = country.strip().upper()
            mapped = COUNTRY_CODES.get(code) if len(code) == 2 and code != "UK" else None
            return {mapped} if mapped else set()
        return set(inferred)

    @staticmethod
    def _employment_type(value: str | None) -> EmploymentType | None:
        if not value:
            return None
        normalized = re.sub(r"[-_]+", " ", value).casefold().strip()
        return _EMPLOYMENT_TYPES.get(normalized)

    def _failure(
        self, target: SourceTarget, status: CollectionStatus, message: str
    ) -> CollectionResult:
        return CollectionResult(source=self.source, target=target, status=status, errors=[message])
