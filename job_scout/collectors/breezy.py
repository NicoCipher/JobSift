from __future__ import annotations

import hashlib
import json
import re
import uuid
from collections import Counter
from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

import httpx

from job_scout.domain.models import (
    CollectionResult,
    CollectionStatus,
    Job,
    RemoteStatus,
    SourceTarget,
)
from job_scout.normalization.core import html_to_text
from job_scout.normalization.country_codes import country_name

_SLUG = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,62})", re.ASCII)
_ID = re.compile(r"[a-f0-9]{10,32}", re.ASCII)
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_UA = "JobSift source verification (public read only)"


class JobPostingParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self._chunk: list[str] | None = None
        self.postings: list[dict] = []
        self.links: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == "a" and isinstance(href := dict(attrs).get("href"), str):
            self.links.append(href)
        if tag == "script" and dict(attrs).get("type") == "application/ld+json":
            self._chunk = []

    def handle_data(self, data):
        if self._chunk is not None:
            self._chunk.append(data)

    def handle_endtag(self, tag):
        if tag != "script" or self._chunk is None:
            return
        raw = "".join(self._chunk)
        self._chunk = None
        try:
            data = json.loads(raw)
        except ValueError:
            return
        stack = data if isinstance(data, list) else [data]
        while stack:
            item = stack.pop()
            if not isinstance(item, dict):
                continue
            if item.get("@type") == "JobPosting":
                self.postings.append(item)
            if isinstance(item.get("@graph"), list):
                stack.extend(item["@graph"])


def _timestamp(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value)
        return stamp.astimezone(UTC) if stamp.utcoffset() is not None else None
    except (OverflowError, ValueError):
        return None


def _publication(value: object) -> datetime | None:
    if isinstance(value, str) and _DATE.fullmatch(value):
        try:
            return datetime.combine(date.fromisoformat(value), time.min, UTC)
        except ValueError:
            return None
    return _timestamp(value)


def _applicant_countries(detail: dict) -> set[str]:
    # Breezy's syndication guidance permits the head office as location
    # for a remote ad. It does not tell us where the applicant may work.
    if detail.get("jobLocationType") != "TELECOMMUTE":
        return set()
    requirements = detail.get("applicantLocationRequirements")
    if not isinstance(requirements, list):
        requirements = [requirements]
    countries: set[str] = set()
    for requirement in requirements:
        if not isinstance(requirement, dict) or requirement.get("@type") != "Country":
            return set()
        label = requirement.get("name")
        if not isinstance(label, str) or not (country := country_name(label)):
            return set()
        countries.add(country)
    return countries


class BreezyCollector:
    """Bounded public-board shadow; not registered in production selectors."""

    source = "breezy"

    def __init__(
        self,
        client: httpx.Client | None = None,
        *,
        budget: int = 12,
        clock: Callable[[], datetime] | None = None,
    ):
        if not 0 <= budget <= 30:
            raise ValueError("Breezy detail budget out of range")
        self.client = client or httpx.Client(
            timeout=10, headers={"User-Agent": _UA}, follow_redirects=False
        )
        self._owns = client is None
        self.budget = budget
        self.detail_budget_exhausted = False
        self.clock = clock or (lambda: datetime.now(UTC))

    def close(self):
        if self._owns:
            self.client.close()

    def _result(self, target, status, *, error=None, jobs=None, raw=None):
        return CollectionResult(
            source=self.source,
            target=target,
            status=status,
            jobs=jobs or [],
            errors=[error] if error else [],
            raw_postings_received=raw,
        )

    def collect(self, target: SourceTarget) -> CollectionResult:
        self.detail_budget_exhausted = False
        board = target.board_id.strip().casefold()
        if not _SLUG.fullmatch(board) or board.endswith("-"):
            return self._result(
                target, CollectionStatus.INVALID_TARGET, error="invalid Breezy board"
            )
        origin = f"https://{board}.breezy.hr"
        try:
            r = self.client.get(origin + "/json", follow_redirects=False)
        except httpx.RequestError:
            return self._result(
                target, CollectionStatus.NETWORK_FAILURE, error="Breezy feed request failed"
            )
        if r.status_code != 200:
            statuses = {
                401: CollectionStatus.AUTHENTICATION_FAILURE,
                403: CollectionStatus.FORBIDDEN,
                404: CollectionStatus.INVALID_TARGET,
                429: CollectionStatus.RATE_LIMITED,
            }
            status = statuses.get(r.status_code, CollectionStatus.PROVIDER_ERROR)
            if r.status_code == 403 and "retry-after" in r.headers:
                status = CollectionStatus.RATE_LIMITED
            return self._result(target, status, error=f"Breezy feed HTTP {r.status_code}")
        try:
            rows = r.json()
        except ValueError:
            rows = None
        if not isinstance(rows, list):
            return self._result(target, CollectionStatus.PARSE_FAILURE, error="invalid Breezy feed")
        if len(rows) > 1500:
            return self._result(
                target,
                CollectionStatus.PARTIAL,
                error="Breezy board exceeds row budget",
                raw=len(rows),
            )
        id_counts = Counter(
            code for row in rows
            if isinstance(row, dict)
            and isinstance(code := row.get("id"), str)
            and _ID.fullmatch(code)
        )
        jobs = []
        errors, calls = 0, 0
        now, throttled = self.clock(), False
        for row in rows:
            if not isinstance(row, dict):
                errors += 1
                continue
            code, name, friendly = row.get("id"), row.get("name"), row.get("friendly_id")
            if (
                not isinstance(code, str)
                or not _ID.fullmatch(code)
                or id_counts[code] != 1
                or not isinstance(name, str)
                or not name.strip()
                or not isinstance(friendly, str)
                or not re.fullmatch(re.escape(code) + r"(?:-[a-z0-9][a-z0-9-]{0,159})?", friendly)
            ):
                errors += 1
                continue
            url = f"{origin}/p/{friendly}"
            published = _timestamp(row.get("published_date"))
            observed_date = None
            applicant_countries = set()
            desc = None
            detail_ok = False
            if published and timedelta(0) <= now - published <= timedelta(hours=72):
                if throttled:
                    errors += 1
                elif calls >= self.budget:
                    self.detail_budget_exhausted = True
                    errors += 1
                else:
                    calls += 1
                    try:
                        page = self.client.get(url, follow_redirects=False)
                        if page.status_code != 200:
                            throttled = (
                                page.status_code in {403, 429} or "retry-after" in page.headers
                            )
                            raise ValueError("incomplete Breezy detail response")
                        parser = JobPostingParser()
                        parser.feed(page.text)
                        candidates = [
                            p
                            for p in parser.postings
                            if isinstance(p.get("title"), str)
                            and p["title"].strip().casefold() == name.strip().casefold()
                        ]
                        apply = urlsplit(url + "/apply")
                        matching_apply = False
                        for href in parser.links:
                            try:
                                candidate = urlsplit(urljoin(url, href))
                            except ValueError:
                                continue
                            if not (candidate.query or candidate.fragment) and (
                                candidate.scheme, candidate.netloc, candidate.path.rstrip("/")
                            ) == (
                                apply.scheme,
                                apply.netloc,
                                apply.path,
                            ):
                                matching_apply = True
                                break
                        if len(candidates) != 1 or not matching_apply:
                            raise ValueError("active posting detail could not be verified")
                        detail = candidates[0]
                        applicant_countries = _applicant_countries(detail)
                        page_date = _publication(detail.get("datePosted"))
                        # A page may reveal an older date than the latest feed activation.
                        # Neither date proves the first opening of the underlying vacancy.
                        if page_date is not None and page_date <= published:
                            observed_date = page_date
                        desc = (
                            detail.get("description")
                            if isinstance(detail.get("description"), str)
                            else None
                        )
                        detail_ok = True
                    except (httpx.HTTPError, ValueError):
                        errors += 1
            places, statuses = set(), set()
            locations = row.get("locations")
            if isinstance(locations, list):
                for loc in locations:
                    if not isinstance(loc, dict) or loc.get("hidden") is True:
                        continue
                    if isinstance(loc.get("name"), str):
                        places.add(loc["name"])
                    rd = loc.get("remote_details")
                    mode = rd.get("value") if isinstance(rd, dict) else None
                    if mode == "hybrid":
                        statuses.add(RemoteStatus.HYBRID)
                    elif mode in ("remote", "remote-location") and loc.get("is_remote") is True:
                        statuses.add(RemoteStatus.REMOTE)
                    elif loc.get("is_remote") is False:
                        statuses.add(RemoteStatus.ONSITE)
                    else:
                        statuses.add(RemoteStatus.UNKNOWN)
            remote = next(iter(statuses)) if len(statuses) == 1 else RemoteStatus.UNKNOWN
            countries = applicant_countries if remote is RemoteStatus.REMOTE else set()
            job = Job(
                id=str(uuid.uuid5(uuid.NAMESPACE_URL, f"breezy:{board}:{code}")),
                source=self.source,
                source_board_id=board,
                source_job_id=code,
                title=name,
                company=target.company,
                employer_id=target.employer_id,
                description_html=desc,
                description_text=html_to_text(desc),
                job_url=url,
                canonical_url=url,
                apply_url=url + "/apply" if detail_ok else None,
                posted_at=None,
                eligible_countries=countries,
                remote_status=remote,
                location_text="; ".join(sorted(places)) or None,
                content_fingerprint=hashlib.sha256(
                    json.dumps(
                        [
                            name,
                            desc,
                            sorted(countries),
                            remote.value,
                            observed_date.isoformat() if observed_date else None,
                        ],
                        ensure_ascii=False,
                    ).encode()
                ).hexdigest(),
                raw_metadata={
                    "feed_published": row.get("published_date"),
                    "detail_verified": detail_ok,
                    "observed_job_page_posting_date": (
                        observed_date.isoformat() if observed_date else None
                    ),
                },
            )
            jobs.append(job)
        return self._result(
            target,
            CollectionStatus.PARTIAL if errors else CollectionStatus.SUCCESS,
            jobs=jobs,
            raw=len(rows),
            error=(
                f"{errors} incomplete rows"
                + ("; detail budget exhausted" if self.detail_budget_exhausted else "")
            )
            if errors
            else None,
        )
