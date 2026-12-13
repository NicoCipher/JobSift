from __future__ import annotations

import hashlib
import html
import json
import re
from collections.abc import Iterable
from html.parser import HTMLParser
from typing import ClassVar
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from job_scout.domain.models import EmploymentType, RemoteStatus
from job_scout.normalization.location import CITY_STATE_PATTERN, US_STATE_CODES

TRACKING_PARAMETERS = {"fbclid", "gclid", "mc_cid", "mc_eid", "ref", "source"}


class _TextExtractor(HTMLParser):
    BLOCKS: ClassVar[set[str]] = {"p", "div", "li", "br", "h1", "h2", "h3", "h4", "tr"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.ignored_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() in {"script", "style"}:
            self.ignored_depth += 1
            return
        if self.ignored_depth:
            return
        if tag.lower() in self.BLOCKS:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in {"script", "style"}:
            self.ignored_depth = max(0, self.ignored_depth - 1)
            return
        if self.ignored_depth:
            return
        if tag.lower() in self.BLOCKS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self.ignored_depth:
            self.parts.append(data)


def html_to_text(value: str | None) -> str | None:
    if value is None:
        return None
    decoded = html.unescape(value)
    parser = _TextExtractor()
    parser.feed(decoded)
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in "".join(parser.parts).splitlines()]
    return "\n".join(line for line in lines if line) or None


def canonicalize_url(value: str) -> str:
    parts = urlsplit(value.strip())
    query = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if not k.lower().startswith("utm_") and k.lower() not in TRACKING_PARAMETERS
    ]
    path = parts.path.rstrip("/") or "/"
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), path, urlencode(query), ""))


def normalize_title(value: str) -> str:
    value = value.casefold().replace("full-stack", "full stack")
    value = re.sub(r"[^a-z0-9+#.]+", " ", value)
    return " ".join(value.split())


def _explicit_us_city_state(value: str | None) -> bool:
    match = CITY_STATE_PATTERN.fullmatch((value or "").strip())
    return bool(
        match
        and match.group(2).upper() in US_STATE_CODES
        and match.group(1).strip().casefold() not in {"remote", "hybrid", "onsite", "on-site"}
    )


def classify_remote(
    location: str | None,
    description: str | None,
    office_names: Iterable[str] = (),
    office_locations: Iterable[str] = (),
) -> RemoteStatus:
    loc = (location or "").casefold()
    body = (description or "").casefold()
    office_location_values = tuple(office_locations)
    office_location_text = " ".join(office_location_values).casefold()
    explicit_remote_offices = " ".join(
        name
        for name in office_names
        if re.fullmatch(
            r"\s*remote(?:\s*[-–—,]?\s*(?:us|usa|united states|global|worldwide))?\s*",
            name,
            re.IGNORECASE,
        )
    ).casefold()
    structured = f"{loc} {office_location_text} {explicit_remote_offices}"
    combined = f"{structured} {body}"

    if re.search(r"\b(hybrid|days? (?:a|per) week (?:in|on)[ -]?office)\b", combined):
        return RemoteStatus.HYBRID
    if re.search(r"\b(on[ -]?site|in[ -]?office)\b", combined):
        return RemoteStatus.ONSITE

    if _explicit_us_city_state(location):
        return RemoteStatus.ONSITE
    if not location and any(_explicit_us_city_state(value) for value in office_location_values):
        return RemoteStatus.ONSITE

    # Structured provider location labels are authoritative. Description text
    # must identify the role or the applicant's arrangement, not a third party's.
    if re.search(r"\bremote\b", structured):
        return RemoteStatus.REMOTE

    negated_remote = re.search(
        r"\b(?:not|isn't|is not|never|no longer|cannot|can't|doesn't|does not)"
        r"\s+(?:a\s+)?(?:fully\s+)?remote\b"
        r"|\b(?:cannot|can't|not able to|unable to|aren't able to|are not able to)"
        r"\s+(?:work(?:ing)?\s+)?(?:fully\s+)?remotely\b"
        r"|\bremote\s+(?:isn't|is not|is no longer)\b"
        r"|\bremote\s+work\s+(?:is\s+)?(?:not|no longer)\b",
        body,
    )
    affirmative_remote = re.search(
        r"\b(?:this|the)\s+(?:role|position|job|opportunity)\s+"
        r"(?:is|will be|remains)\s+(?:(?:fully|100\s*%|100\s+percent)\s+remote|remote[- ]only)\b"
        r"|\b(?:this|the)\s+(?:role|position|job|opportunity)\s+is\s+remote[- ]only\b"
        r"|\b(?:you will|you can|you may)\s+work(?:ing)?\s+"
        r"(?:fully\s+remotely|remotely\s+from\s+anywhere)\b"
        r"|\b(?:this|the)\s+(?:is\s+)?(?:a\s+)?"
        r"(?:fully|100\s*%|100\s+percent)\s+remote"
        r"(?:\s+[a-z][a-z0-9&/-]*){0,5}\s+"
        r"(?:role|position|job|opportunity)\b"
        r"|(?:fully|100\s*%|100\s+percent)\s+remote\s+"
        r"(?:role|position|job|opportunity)\b"
        r"|\bremote[- ]only\s+(?:role|position|job|opportunity)\b",
        body,
    )
    # A dedicated job-location line can explicitly offer a regional remote
    # option beside an office. Do not infer market eligibility here; that
    # still comes from the separate market evidence and brief.
    remote_location_option = re.search(
        r"(?m)^[ \t]*location:[ \t]*[a-z][a-z .,'’\-]{1,70}"
        r"[ \t]+or[ \t]+remote[ \t]*"
        r"\((?:north america|united states|u\.?s\.?(?:a\.?)?)\)[ \t]*$",
        body,
    )
    if (affirmative_remote or remote_location_option) and not negated_remote:
        return RemoteStatus.REMOTE
    return RemoteStatus.UNKNOWN


def content_fingerprint(
    *,
    title: str,
    description: str | None,
    location: str | None,
    employment_type: EmploymentType | None,
) -> str:
    payload = {
        "title": normalize_title(title),
        "description": re.sub(r"\s+", " ", (description or "").strip()),
        "location": re.sub(r"\s+", " ", (location or "").casefold().strip()),
        "employment_type": employment_type.value if employment_type else None,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
