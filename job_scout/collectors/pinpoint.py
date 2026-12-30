"""Isolated reader for Pinpoint posting variants. Not a production provider."""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from collections import Counter
from datetime import UTC, datetime
from html.parser import HTMLParser
from urllib.parse import urljoin

import httpx

from job_scout.domain.models import CollectionResult, CollectionStatus, Job, RemoteStatus
from job_scout.normalization.core import html_to_text
from job_scout.normalization.country_codes import country_name

_BOARD = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_PATH = re.compile(r"/en/postings/([a-f0-9-]{36})")
_ROLE = re.compile(
    r"software|developer|devops|full[ -]?stack|front[ -]?end|back[ -]?end|"
    r"platform|data engineer|sdet|site reliability|automation engineer|programmer|"
    r"machine learning|database administrator|developer productivity",
    re.IGNORECASE,
)


class _Page(HTMLParser):
    def __init__(self):
        super().__init__()
        self.chunk: list[str] | None = None
        self.jobs: list[dict] = []
        self.links: list[str] = []

    def handle_starttag(self, tag, attrs):
        attr = dict(attrs)
        if tag == "a" and isinstance(attr.get("href"), str):
            self.links.append(attr["href"])
        if tag == "script" and attr.get("type") == "application/ld+json":
            self.chunk = []

    def handle_data(self, data):
        if self.chunk is not None:
            self.chunk.append(data)

    def handle_endtag(self, tag):
        if tag != "script" or self.chunk is None:
            return
        payload, self.chunk = "".join(self.chunk), None
        try:
            candidate = json.loads(payload)
        except ValueError:
            return
        if isinstance(candidate, dict) and candidate.get("@type") == "JobPosting":
            self.jobs.append(candidate)


def _date(value, now):
    try:
        result = datetime.fromisoformat(value)
        stamp = result.astimezone(UTC) if result.utcoffset() is not None else None
        return stamp if stamp is not None and stamp <= now else None
    except (OverflowError, ValueError, TypeError):
        return None


def _geography(detail):
    requirement = detail.get("applicantLocationRequirements")
    if not isinstance(requirement, dict) or requirement.get("@type") != "Country":
        return set()
    location = detail.get("jobLocation")
    address = location.get("address") if isinstance(location, dict) else None
    code = address.get("addressCountry") if isinstance(address, dict) else None
    label = requirement.get("name")
    name = country_name(code) if isinstance(code, str) else None
    return (
        {name} if name and isinstance(label, str) and name.casefold() == label.casefold() else set()
    )


class PinpointCollector:
    source = "pinpoint"

    def __init__(self, client=None, *, budget=12, clock=None):
        if not 0 <= budget <= 20:
            raise ValueError("Pinpoint detail budget must be between 0 and 20")
        self.client = client or httpx.Client(timeout=8, follow_redirects=False)
        self._owns_client = client is None
        self.budget = budget
        self.clock = clock or (lambda: datetime.now(UTC))

    def close(self):
        if self._owns_client:
            self.client.close()

    def collect(self, target):
        board = target.board_id.strip().casefold()

        def result(status, *, jobs=None, error=None, raw=None):
            return CollectionResult(
                source=self.source,
                target=target,
                status=status,
                jobs=jobs or [],
                errors=[error] if error else [],
                raw_postings_received=raw,
            )

        if not _BOARD.fullmatch(board):
            return result(CollectionStatus.INVALID_TARGET, error="invalid Pinpoint board")
        origin = f"https://{board}.pinpointhq.com"
        try:
            response = self.client.get(origin + "/postings.json", follow_redirects=False)
        except httpx.RequestError:
            return result(CollectionStatus.NETWORK_FAILURE, error="Pinpoint feed request failed")
        if response.status_code != 200:
            status = {
                404: CollectionStatus.INVALID_TARGET,
                429: CollectionStatus.RATE_LIMITED,
                403: CollectionStatus.FORBIDDEN,
            }.get(
                response.status_code,
                CollectionStatus.PROVIDER_ERROR,
            )
            return result(status, error=f"Pinpoint feed HTTP {response.status_code}")
        try:
            payload = response.json()
        except ValueError:
            payload = None
        rows = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(rows, list):
            return result(CollectionStatus.PARSE_FAILURE, error="invalid Pinpoint feed")
        if len(rows) > 1500:
            return result(
                CollectionStatus.PARTIAL, error="Pinpoint feed exceeds row budget", raw=len(rows)
            )

        path_counts = Counter(
            path for row in rows
            if isinstance(row, dict)
            and isinstance(path := row.get("path"), str)
            and _PATH.fullmatch(path)
        )
        jobs = []
        calls, incomplete, throttled = 0, 0, False
        now = self.clock()
        for row in rows:
            if not isinstance(row, dict):
                incomplete += 1
                continue
            nested = row.get("job")
            group = nested.get("id") if isinstance(nested, dict) else None
            path, title = row.get("path"), row.get("title")
            match = _PATH.fullmatch(path) if isinstance(path, str) else None
            if (
                not match
                or not isinstance(group, str)
                or not re.fullmatch(r"[0-9]{1,20}", group)
                or not isinstance(title, str)
                or not title.strip()
            ):
                incomplete += 1
                continue
            variant = match[1]
            try:
                if str(uuid.UUID(variant)) != variant:
                    raise ValueError
            except ValueError:
                incomplete += 1
                continue
            url = origin + path
            if path_counts[path] != 1 or row.get("url") != url:
                incomplete += 1
                continue
            date, apply, countries = None, None, set()
            mode = row.get("workplace_type")
            description = (
                row.get("description") if isinstance(row.get("description"), str) else None
            )
            if mode == "remote" and _ROLE.search(title):
                if calls >= self.budget or throttled:
                    incomplete += 1
                else:
                    calls += 1
                    try:
                        page = self.client.get(url, follow_redirects=False)
                        if page.status_code != 200:
                            throttled = (
                                page.status_code in (403, 429) or "retry-after" in page.headers
                            )
                            raise ValueError("incomplete Pinpoint detail response")
                        parsed = _Page()
                        parsed.feed(page.text)
                        details = [
                            item
                            for item in parsed.jobs
                            if isinstance(item.get("identifier"), dict)
                            and item["identifier"].get("value") == variant
                            and isinstance(item.get("title"), str)
                            and item["title"].strip().casefold() == title.strip().casefold()
                        ]
                        direct_apply = url + "/applications/new"
                        if len(details) != 1 or not any(
                            urljoin(url, href) == direct_apply for href in parsed.links
                        ):
                            raise ValueError("missing exact posting or application link")
                        detail = details[0]
                        if detail.get("jobLocationType") != "TELECOMMUTE":
                            raise ValueError("remote detail disagreement")
                        countries = _geography(detail)
                        date = _date(detail.get("datePosted"), now)
                        apply = direct_apply
                    except (httpx.HTTPError, ValueError):
                        incomplete += 1
            remote = (
                {
                    "hybrid": RemoteStatus.HYBRID,
                    "onsite": RemoteStatus.ONSITE,
                }.get(mode, RemoteStatus.UNKNOWN)
                if isinstance(mode, str)
                else RemoteStatus.UNKNOWN
            )
            if mode == "remote" and apply:
                remote = RemoteStatus.REMOTE
            jobs.append(
                Job(
                    id=str(uuid.uuid5(uuid.NAMESPACE_URL, f"pinpoint:{board}:{variant}")),
                    source=self.source,
                    source_board_id=board,
                    source_job_id=variant,
                    title=title,
                    company=target.company,
                    employer_id=target.employer_id,
                    job_url=url,
                    canonical_url=url,
                    apply_url=apply,
                    posted_at=None,
                    eligible_countries=countries,
                    remote_status=remote,
                    description_html=description,
                    description_text=html_to_text(description),
                    content_fingerprint=hashlib.sha256(
                        json.dumps(
                            [
                                title,
                                description,
                                sorted(countries),
                                remote.value,
                                date.isoformat() if date else None,
                            ],
                        ).encode()
                    ).hexdigest(),
                    raw_metadata={
                        "requisition_group": group,
                        "latest_opening_date": date.isoformat() if date else None,
                    },
                )
            )
        return result(
            CollectionStatus.PARTIAL if incomplete else CollectionStatus.SUCCESS,
            jobs=jobs,
            raw=len(rows),
            error=f"{incomplete} incomplete rows" if incomplete else None,
        )