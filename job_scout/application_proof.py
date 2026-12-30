"""Bounded, read-only evidence of visible candidate form controls.

Only opt-in disposable validation uses this probe. A visible form is not a
successful application, delivery permission or an independent freshness check.
"""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from dataclasses import dataclass
from datetime import date
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

import httpx

from job_scout.domain.models import Job

_MAX_BODY = 2 * 1024 * 1024
_REDIRECTS = {301, 302, 303, 307, 308}
_VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
_INERT = {"script", "style", "template", "noscript", "textarea", "iframe", "head", "svg", "object"}
_HIDDEN_STYLE = re.compile(
    r"display\s*:\s*none|visibility\s*:\s*(?:hidden|collapse)"
    r"|opacity\s*:\s*(?:0+(?:\.0*)?|\.0+)%?(?=\s|;|!|$)",
    re.IGNORECASE,
)
_CLOSED = re.compile(
    r"\b(?:no longer accepting (?:new )?applications"
    r"|applications (?:are )?(?:closed|no longer (?:being )?accepted)"
    r"|(?:job(?: posting)?|position|vacancy|opening) (?:is |has (?:been )?)?"
    r"(?:closed|filled|expired|unavailable|no longer (?:available|open)))\b",
    re.IGNORECASE,
)
_COORD = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")


def _exact(job: Job, url: str) -> bool:
    # Reject encoded path separators, alternate ports, credentials, fragments
    # and unrecognized parameters before any HTTP normalization or request.
    if not isinstance(url, str) or not url.isascii() or any(c.isspace() for c in url) or "\\" in url:
        return False
    try:
        p = urlsplit(url)
        if p.scheme != "https" or p.netloc != p.hostname or p.fragment or "%" in p.path:
            return False
    except ValueError:
        return False
    segments = p.path.removeprefix("/").removesuffix("/").split("/")
    if job.source == "personio":
        from job_scout.personio_identity import exact_personio_coordinates

        return (job.apply_url is not None and url == str(job.apply_url)
                and p.path.endswith("/apply")
                and exact_personio_coordinates(url, allow_application=True) == (job.source_board_id, job.source_job_id)
                and exact_personio_coordinates(str(job.canonical_url)) == (job.source_board_id, job.source_job_id))
    if job.source == "breezy":
        from job_scout.breezy_identity import exact_breezy_coordinates

        return (url == str(job.canonical_url) + "/apply"
                and exact_breezy_coordinates(url, allow_application=True) == (job.source_board_id, job.source_job_id))
    if job.source == "pinpoint":
        from job_scout.pinpoint_identity import exact_pinpoint_coordinates

        return (
            url == str(job.canonical_url) + "/applications/new"
            and exact_pinpoint_coordinates(url, allow_application=True) == (job.source_board_id, job.source_job_id)
        )
    if job.source == "recruitee":
        from job_scout.recruitee_identity import (
            exact_recruitee_coordinates,
            recruitee_canonical_url,
        )
        return (
            exact_recruitee_coordinates(url, allow_application=True) == (job.source_board_id, job.source_job_id)
            and url.endswith("/c/new") and recruitee_canonical_url(url) == str(job.canonical_url)
        )
    if job.source == "teamtailor":
        from job_scout.teamtailor_identity import (
            exact_teamtailor_coordinates,
            teamtailor_canonical_url,
        )

        return (
            exact_teamtailor_coordinates(url, allow_application=True) == (job.source_board_id, job.source_job_id)
            and url.endswith("/applications/new")
            and teamtailor_canonical_url(url) == str(job.canonical_url)
        )
    if job.source == "workable":
        from job_scout.workable_identity import exact_workable_coordinates

        return (
            exact_workable_coordinates(url) == (job.source_board_id, job.source_job_id)
            and url.rstrip("/").endswith("/apply")
        )
    if job.source == "gem":
        from job_scout.gem_identity import exact_gem_coordinates

        # Public Job Board API documents absolute_url as the hosted exact
        # posting/application page. No undocumented /apply or API submit route.
        return exact_gem_coordinates(url) == (job.source_board_id, job.source_job_id)
    if job.source == "ashby":
        try:
            posting = str(uuid.UUID(job.source_job_id))
        except ValueError:
            return False
        return bool(
            p.hostname == "jobs.ashbyhq.com" and not p.query
            and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", job.source_board_id)
            and job.source_job_id == posting
            and segments == [job.source_board_id, posting, "application"]
        )
    if len(segments) not in (2, 3) or (len(segments) == 3 and segments[2] != "apply"):
        return False
    tenant, posting = segments[:2]
    if not _COORD.fullmatch(tenant) or not _COORD.fullmatch(posting):
        return False
    if job.source == "smartrecruiters":
        return (
            p.hostname == "jobs.smartrecruiters.com" and p.query in ("", "oga=true")
            and tenant.casefold() == job.source_board_id.casefold()
            and job.source_job_id.isascii() and job.source_job_id.isdecimal()
            and (posting == job.source_job_id or posting.startswith(job.source_job_id + "-"))
        )
    if job.source == "lever":
        instance, _, site = job.source_board_id.partition(":")
        host = {"global": "jobs.lever.co", "eu": "jobs.eu.lever.co"}.get(instance)
        try:
            exact_id = str(uuid.UUID(job.source_job_id)) == job.source_job_id.lower()
        except ValueError:
            return False
        return bool(host and p.hostname == host and not p.query and tenant == site
                    and exact_id and posting.lower() == job.source_job_id.lower())
    return False


class _ApplicationForm(HTMLParser):
    def __init__(self, job: Job, url: str):
        super().__init__(convert_charrefs=True)
        self.job = job
        self.url = url
        self.stack: list[tuple[str, bool]] = []
        self.controls: set[str] | None = None
        self.proven = 0
        self.invalid = False
        self.visible_text: list[str] = []
        self.recruitee_visible_labels: set[str] = set()
        self.recruitee_current_label: str | None = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if len(a) != len(attrs):
            self.invalid = True
        disabled = (
            "hidden" in a or "inert" in a or "disabled" in a
            or (a.get("aria-hidden") or "").lower() == "true"
            or (a.get("aria-disabled") or "").lower() == "true"
            or _HIDDEN_STYLE.search(a.get("style") or "") is not None
            or tag in _INERT or (tag in {"details", "dialog"} and "open" not in a)
            or any(value for _, value in self.stack)
        )
        # Recruitee's captured native CV input is a keyboard-focusable full
        # upload overlay with opacity:0, paired to an explicit visible label.
        # Do not mistake an arbitrary hidden file control for a usable form.
        if self.job.source == "recruitee" and self.controls is not None:
            if tag == "label" and not disabled and isinstance(a.get("for"), str):
                self.recruitee_current_label = a["for"]
            if (
                tag == "input" and a.get("name") == "candidate.cv" and a.get("type") == "file"
                and a.get("id") in self.recruitee_visible_labels and a.get("tabindex") == "0"
                and not any(k in a for k in ("hidden", "inert", "disabled", "readonly"))
                and (a.get("aria-hidden") or "").lower() != "true"
                and (a.get("aria-disabled") or "").lower() != "true"
                and not any(value for _, value in self.stack)
                and (a.get("style") or "").replace(" ", "").lower() ==
                    "width:100%;overflow:hidden;position:absolute;top:0px;left:0px;opacity:0;height:100%;cursor:pointer"
            ):
                disabled = False
        if tag == "base":  # Otherwise relative action/redirect interpretation differs.
            self.invalid = True
        if tag == "form":
            if self.controls is not None:
                self.invalid = True
            # A dialog submission only dismisses the dialog.
            if not disabled and (a.get("method") or "").strip().lower() != "dialog":
                action = a.get("action") or self.url
                resolved = urljoin(self.url, action)
                if (
                    self.job.source == "pinpoint"
                    and _exact(self.job, self.url)
                    and (a.get("method") or "").lower() == "post"
                    and resolved == str(self.job.canonical_url) + "/applications"
                ) or (self.job.source != "pinpoint" and _exact(self.job, resolved)
                      and (self.job.source != "recruitee" or a.get("id") == "offer-application-form")):
                    self.controls = set()
                    self.recruitee_visible_labels.clear()
                    self.recruitee_current_label = None
        elif self.controls is not None and not disabled and tag in {"input", "button"}:
            kind = (a.get("type") or ("submit" if tag == "button" else "text")).lower()
            name = re.sub(r"[^a-z]", "", (a.get("name") or a.get("id") or "").lower())
            if self.job.source == "pinpoint":
                name = {
                    "applicationformapplicationfirstname": "firstname",
                    "applicationformapplicationlastname": "lastname",
                    "applicationformapplicationemail": "email",
                }.get(name, name)
            # Controls explicitly associated with other forms or another action
            # cannot establish the current exact candidate application path.
            if ("form" in a or "formaction" in a or "readonly" in a or kind == "hidden"
                    or (a.get("formmethod") or "").strip().lower() == "dialog"):
                pass
            elif self.job.source == "recruitee" and tag == "input" and kind == "text" and name == "candidatename":
                self.controls.add("full")
            elif self.job.source == "recruitee" and tag == "input" and kind == "file" and name == "candidatecv":
                self.controls.add("resume")
            elif self.job.source == "recruitee":
                if tag == "input" and kind == "email" and name == "candidateemail":
                    self.controls.add("email")
                elif kind == "submit":
                    self.controls.add("submit")
            elif tag == "input" and (kind == "email" or (kind == "text" and name in {"email", "emailaddress"})):
                self.controls.add("email")
            elif tag == "input" and kind == "text" and name in {"firstname", "givenname"}:
                self.controls.add("first")
            elif tag == "input" and kind == "text" and name in {"lastname", "familyname"}:
                self.controls.add("last")
            elif tag == "input" and kind == "file" and name in {"resume", "cv", "resumefile", "cvfile"}:
                self.controls.add("resume")
            elif kind == "submit":
                self.controls.add("submit")
        if tag not in _VOID:
            if len(self.stack) >= 256:
                raise ValueError("HTML nesting exceeded")
            self.stack.append((tag, disabled))

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        if tag == "label":
            self.recruitee_current_label = None
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                if tag == "form" and self.controls is not None:
                    fields = self.controls
                    if (self.job.source == "recruitee" and {"full", "email", "resume", "submit"} <= fields) or (
                        self.job.source != "recruitee" and {"email", "submit"} <= fields and (
                            "resume" in fields or {"first", "last"} <= fields
                        )
                    ):
                        self.proven += 1
                    self.controls = None
                elif any(parent == "form" for parent, _ in self.stack[i + 1:]):
                    self.invalid = True
                    self.controls = None
                del self.stack[i:]
                break

    def handle_data(self, data):
        if not any(hidden for _, hidden in self.stack):
            self.visible_text.append(data)
            if self.recruitee_current_label is not None and data.strip():
                self.recruitee_visible_labels.add(self.recruitee_current_label)

    def status(self) -> str:
        # Stale controls can survive a closure banner. Normalize visible
        # whitespace across inline tags and non-breaking spaces before proof.
        if _CLOSED.search(" ".join(" ".join(self.visible_text).split())):
            return "form_closed_signal"
        return ("visible_application_controls" if self.proven == 1 and not self.invalid
                and self.controls is None else "form_controls_unproven")


_ASHBY_APP_DATA_MARKER = re.compile(r"window\.__appData\s*=\s*")
_ASHBY_GQL_URL = "https://jobs.ashbyhq.com/api/non-user-graphql"
_ASHBY_APPLICATION_FORM_QUERY = (
    "query ApiJobPosting($organizationHostedJobsPageName: String!, $jobPostingId: String!) {"
    " jobPosting(organizationHostedJobsPageName: $organizationHostedJobsPageName, jobPostingId: $jobPostingId) {"
    " id isListed isConfidential publishedDate applicationDeadline"
    " applicationForm { sections { fieldEntries { isRequired field } } } } }"
)


def _unique_json_object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("ambiguous provider JSON")
        value[key] = item
    return value


def _ashby_spa_posting(html_text: str) -> tuple[bool, dict | None]:
    """Extract Ashby's window.__appData posting object strictly via raw_decode."""
    match = _ASHBY_APP_DATA_MARKER.search(html_text)
    if match is None:
        return False, None
    try:
        data, _ = json.JSONDecoder(object_pairs_hook=_unique_json_object).raw_decode(html_text, match.end())
    except (ValueError, TypeError, RecursionError):
        return True, None
    if not isinstance(data, dict) or data.get("maintenanceMode") is True:
        return True, None
    posting = data.get("posting")
    return True, posting if isinstance(posting, dict) else None


def _probe_ashby_application_form(
    job: Job,
    client: httpx.Client,
    url: str,
    raw_html: bytes,
    html_text: str,
    *,
    calls: int,
    remaining_requests: int,
) -> ApplicationProof:
    """Confirm an Ashby SPA posting exposes active applicationForm controls via public GET."""
    found, posting = _ashby_spa_posting(html_text)
    if not found:
        return ApplicationProof("form_controls_unproven", calls)
    if posting is None:
        return ApplicationProof("form_controls_unproven", calls)
    if posting.get("id") != job.source_job_id:
        return ApplicationProof("form_controls_unproven", calls)
    if posting.get("isListed") is False:
        return ApplicationProof("form_closed_signal", calls)
    if (
        posting.get("isListed") is not True
        or posting.get("isConfidential") is not False
        or posting.get("applicationDeadline") is not None
    ):
        return ApplicationProof("form_controls_unproven", calls)
    if calls >= remaining_requests:
        return ApplicationProof("budget_held", calls)

    calls += 1
    params = {
        "op": "ApiJobPosting",
        "query": _ASHBY_APPLICATION_FORM_QUERY,
        "variables": json.dumps(
            {
                "organizationHostedJobsPageName": job.source_board_id,
                "jobPostingId": job.source_job_id,
            },
            separators=(",", ":"),
        ),
    }
    request = httpx.Request(
        "GET",
        _ASHBY_GQL_URL,
        params=params,
        headers={"Accept": "application/json", "Accept-Encoding": "identity"},
    )
    try:
        response = client.send(request, stream=True, follow_redirects=False, auth=None)
    except (httpx.HTTPError, ValueError):
        return ApplicationProof("form_request_held", calls)
    try:
        status = response.status_code
        if status in {404, 410}:
            return ApplicationProof("form_closed_signal", calls)
        if status == 429 or (status == 403 and "retry-after" in response.headers):
            return ApplicationProof("form_rate_limited", calls)
        if status != 200:
            return ApplicationProof(f"form_http_{status}", calls)
        if (
            response.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json"
            or response.headers.get("content-encoding", "identity").strip().lower() != "identity"
            or "content-range" in response.headers
        ):
            return ApplicationProof("form_controls_unproven", calls)
        lengths = response.headers.get_list("content-length")
        if lengths and (
            len(lengths) != 1
            or not lengths[0].isascii()
            or not lengths[0].isdecimal()
            or len(lengths[0]) > 8
            or not 0 < int(lengths[0]) <= _MAX_BODY
            or "transfer-encoding" in response.headers
        ):
            return ApplicationProof("form_body_held", calls)
        raw_gql = bytearray()
        for chunk in response.iter_bytes():
            if len(raw_gql) + len(chunk) > _MAX_BODY:
                return ApplicationProof("form_body_held", calls)
            raw_gql.extend(chunk)
        if not raw_gql or (lengths and len(raw_gql) != int(lengths[0])):
            return ApplicationProof("form_body_held", calls)
        payload = json.loads(raw_gql.decode("utf-8"), object_pairs_hook=_unique_json_object)
        if not isinstance(payload, dict) or payload.get("errors"):
            return ApplicationProof("form_controls_unproven", calls)
        data = payload.get("data")
        if not isinstance(data, dict) or "jobPosting" not in data:
            return ApplicationProof("form_controls_unproven", calls)
        jp = data["jobPosting"]
        if jp is None:
            return ApplicationProof("form_closed_signal", calls)
        if not isinstance(jp, dict) or jp.get("id") != job.source_job_id:
            return ApplicationProof("form_controls_unproven", calls)
        if jp.get("isListed") is False:
            return ApplicationProof("form_closed_signal", calls)
        if (
            jp.get("isListed") is not True
            or jp.get("isConfidential") is not False
            or jp.get("applicationDeadline") is not None
        ):
            return ApplicationProof("form_controls_unproven", calls)
        if job.posted_at is not None and jp.get("publishedDate") is not None:
            pub_day = jp.get("publishedDate")
            if type(pub_day) is not str:
                return ApplicationProof("form_controls_unproven", calls)
            if abs((date.fromisoformat(pub_day) - job.posted_at.date()).days) > 1:
                return ApplicationProof("form_controls_unproven", calls)
        app_form = jp.get("applicationForm")
        sections = app_form.get("sections") if isinstance(app_form, dict) else None
        if not isinstance(sections, list) or not sections:
            return ApplicationProof("form_controls_unproven", calls)
        has_email = False
        has_resume = False
        for section in sections:
            if not isinstance(section, dict):
                return ApplicationProof("form_controls_unproven", calls)
            entries = section.get("fieldEntries")
            if not isinstance(entries, list):
                return ApplicationProof("form_controls_unproven", calls)
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                field = entry.get("field")
                if not isinstance(field, dict) or field.get("isDeactivated") is True:
                    continue
                path = field.get("path")
                ftype = field.get("type")
                if path == "_systemfield_email" or ftype == "Email":
                    has_email = True
                if path == "_systemfield_resume" or ftype == "File":
                    has_resume = True
        if not (has_email and has_resume):
            return ApplicationProof("form_controls_unproven", calls)
        digest = hashlib.sha256(bytes(raw_html) + b"\n" + bytes(raw_gql)).hexdigest()
        return ApplicationProof("visible_application_controls", calls, url, digest)
    except (httpx.HTTPError, UnicodeError, ValueError, RecursionError):
        return ApplicationProof("form_request_held", calls)
    finally:
        response.close()


@dataclass(frozen=True)
class ApplicationProof:
    status: str
    requests: int
    form_url: str | None = None
    body_sha256: str | None = None


def probe_application(job: Job, client: httpx.Client, *, remaining_requests: int,
                      retain_observed_form_url: bool = False) -> ApplicationProof:
    """At most one redirect to the same exact provider/tenant/job. Never POST."""
    if remaining_requests <= 0:
        return ApplicationProof("budget_held", 0)
    url = str(job.apply_url or job.canonical_url)
    if not _exact(job, url):
        return ApplicationProof("exact_form_route_unproven", 0)
    initial = url
    calls = 0
    try:
        while calls < min(remaining_requests, 2):
            calls += 1
            # No automatic redirects, no cross-provider fetches; bound raw
            # response length before parsing. Identity encoding avoids inflate.
            request = httpx.Request("GET", url, headers={"Accept": "text/html", "Accept-Encoding": "identity"})
            response = client.send(request, stream=True, follow_redirects=False, auth=None)
            try:
                status = response.status_code
                if status in _REDIRECTS:
                    locations = response.headers.get_list("location")
                    if len(locations) != 1 or not locations[0] or any(
                        c.isspace() for c in locations[0]
                    ) or "\\" in locations[0]:
                        return ApplicationProof("form_redirect_unproven", calls)
                    target = urljoin(url, locations[0])
                    if (not _exact(job, target) or urlsplit(target).netloc != urlsplit(initial).netloc
                            or target in {initial, url} or calls == 2):
                        return ApplicationProof("form_redirect_unproven", calls)
                    if calls >= remaining_requests:
                        return ApplicationProof("budget_held", calls)
                    url = target
                    continue
                if status in {404, 410}:
                    return ApplicationProof("form_closed_signal", calls)
                if status == 429 or (status == 403 and "retry-after" in response.headers):
                    return ApplicationProof("form_rate_limited", calls)
                if status != 200:
                    return ApplicationProof(f"form_http_{status}", calls)
                if (
                    response.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "text/html"
                    or response.headers.get("content-encoding", "identity").strip().lower() != "identity"
                    or "content-range" in response.headers
                ):
                    return ApplicationProof("form_html_unproven", calls)
                lengths = response.headers.get_list("content-length")
                if lengths and (len(lengths) != 1 or not lengths[0].isascii()
                                or not lengths[0].isdecimal() or len(lengths[0]) > 8
                                or not 0 < int(lengths[0]) <= _MAX_BODY
                                or "transfer-encoding" in response.headers):
                    return ApplicationProof("form_body_held", calls)
                raw = bytearray()
                for chunk in response.iter_bytes():
                    if len(raw) + len(chunk) > _MAX_BODY:
                        return ApplicationProof("form_body_held", calls)
                    raw.extend(chunk)
                if not raw or (lengths and len(raw) != int(lengths[0])):
                    return ApplicationProof("form_body_held", calls)
                html_text = raw.decode("utf-8")
                parser = _ApplicationForm(job, url)
                parser.feed(html_text)
                parser.close()
                status = parser.status()
                if job.source == "ashby" and status == "form_controls_unproven":
                    return _probe_ashby_application_form(
                        job,
                        client,
                        url,
                        raw,
                        html_text,
                        calls=calls,
                        remaining_requests=remaining_requests,
                    )
                if job.source in {"ashby", "gem", "workable", "teamtailor", "pinpoint", "personio", "breezy"} and status == "visible_application_controls":
                    return ApplicationProof(status, calls, url, hashlib.sha256(raw).hexdigest())
                if retain_observed_form_url and status == "visible_application_controls":
                    return ApplicationProof(status, calls, url, hashlib.sha256(raw).hexdigest())
                return ApplicationProof(status, calls)
            finally:
                response.close()
    except (httpx.HTTPError, UnicodeError, ValueError, RecursionError):
        return ApplicationProof("form_request_held", calls)
    return ApplicationProof("form_redirect_unproven", calls)
