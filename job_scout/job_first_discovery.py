"""Opt-in job-first ATS board discovery wired into the existing discovery store.

Disabled by default until external-source usage permission is clear. Currently
supports Jobicy's free public API (`usa` and `europe` engineering feeds) strictly
for discovering new canonical employer ATS boards (Greenhouse, Ashby, Lever).
Job-board timestamps such as Jobicy ``pubDate`` are never persisted or treated
as original posting publication proof; every discovered board still flows
through JobSift's existing admission probe, collector, matcher, and 72-hour
original-proof freshness rules.
"""

from __future__ import annotations

import html
import os
import re
import time
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote

import httpx

from job_scout.greenhouse_request import GreenhouseAttemptDenied, greenhouse_request
from job_scout.storage.source_discovery import SourceDiscoveryStore

JOBICY_API_URL = "https://jobicy.com/api/jobs"
JOBICY_DISCOVERY_SOURCE = "jobicy-api"
JOBICY_ATTRIBUTION = "Jobicy (https://jobicy.com)"
JOBICY_REGIONS = ("usa", "europe")
JOBICY_INDUSTRY = "engineering"
JOBICY_MIN_POLL_INTERVAL = timedelta(minutes=60)
JOBICY_PAGE_COUNT = 100

JOB_FIRST_SOURCES_ENV = "JOBSIFT_JOB_FIRST_SOURCES"
SUPPORTED_JOB_FIRST_SOURCES = ("jobicy",)
DEFAULT_JOB_FIRST_SOURCES: tuple[str, ...] = ()

_ATS_URL_RE = re.compile(
    r"https?://(?:boards\.greenhouse\.io|job-boards\.greenhouse\.io|"
    r"boards\.eu\.greenhouse\.io|job-boards\.eu\.greenhouse\.io|"
    r"jobs\.ashbyhq\.com|jobs\.lever\.co|jobs\.eu\.lever\.co|"
    r"jobs\.smartrecruiters\.com|careers\.smartrecruiters\.com|"
    r"[a-z0-9-]+\.wd\d+\.myworkdayjobs\.com)"
    r"/[^\s\"'<>)\]\\]+",
    re.IGNORECASE,
)

_SOFTWARE_TITLE_RE = re.compile(
    r"\b(?:software|back[- ]?end|front[- ]?end|full[- ]?stack|developer|"
    r"application engineer|platform engineer|mobile engineer|ios engineer|"
    r"android engineer|web engineer|devops|site reliability|\bsre\b|"
    r"infrastructure engineer|cloud engineer|data engineer|ml engineer|"
    r"machine learning engineer|ai engineer|llm engineer|security engineer|"
    r"qa automation|sdet|embedded|firmware|systems engineer|product engineer|"
    r"golang|rust|python|typescript|react|java|kotlin|swift|c\+\+)\b",
    re.IGNORECASE,
)

_EXCLUDED_TITLE_RE = re.compile(
    r"\b(?:engineering manager|software engineering manager|director|"
    r"vp\b|vice president|head of|technical program manager|product manager|"
    r"project manager|program manager|solutions? engineer|sales engineer|"
    r"support engineer|production support|account executive|account manager|"
    r"recruiter|counsel|legal|marketing|finance|customer success|"
    r"fire protection|electrical|mechanical|civil|structural|process engineer|"
    r"chemical|hvac|manufacturing|supply chain|biomedical)\b",
    re.IGNORECASE,
)

_COMPANY_SUFFIX_RE = re.compile(
    r"\b(?:inc|llc|ltd|corp|corporation|co|technologies|group|software|labs|ab|gmbh)\b\.?",
    re.IGNORECASE,
)

_TITLE_STOPWORDS = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "remote",
        "senior",
        "staff",
        "lead",
        "principal",
        "junior",
        "mid",
        "usa",
        "emea",
        "europe",
    }
)


def parse_job_first_sources(raw: str | None) -> tuple[str, ...]:
    """Parse an allowlist of job-first discovery sources.

    ``None`` falls back to ``DEFAULT_JOB_FIRST_SOURCES``; ``""`` or ``"none"``
    disables all job-first sources cleanly.
    """
    if raw is None:
        return DEFAULT_JOB_FIRST_SOURCES
    cleaned = raw.strip().lower()
    if not cleaned or cleaned == "none":
        return ()
    selected: list[str] = []
    for part in cleaned.split(","):
        name = part.strip().lower()
        if not name or name == "none":
            continue
        if name not in SUPPORTED_JOB_FIRST_SOURCES:
            allowed = ", ".join(SUPPORTED_JOB_FIRST_SOURCES)
            raise ValueError(
                f"Unsupported job-first discovery source {name!r}; expected one of: {allowed}, none"
            )
        if name not in selected:
            selected.append(name)
    return tuple(selected)


def configured_job_first_sources() -> tuple[str, ...]:
    """Read enabled job-first sources from ``JOBSIFT_JOB_FIRST_SOURCES``."""
    return parse_job_first_sources(os.environ.get(JOB_FIRST_SOURCES_ENV))


def is_software_lead_title(title: str) -> bool:
    """Return True only for engineering/software IC role titles."""
    text = html.unescape(title or "").strip()
    if not text:
        return False
    if _EXCLUDED_TITLE_RE.search(text):
        return False
    return bool(_SOFTWARE_TITLE_RE.search(text))


def _norm_company(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", html.unescape(value or "").lower())


def _title_tokens(title: str) -> set[str]:
    return {
        token
        for token in re.findall(r"[a-z0-9]+", html.unescape(title or "").lower())
        if len(token) > 2 and token not in _TITLE_STOPWORDS
    }


def candidate_slugs(company_name: str, company_slug: str = "") -> tuple[str, ...]:
    """Return up to two normalized slug guesses for a company."""
    raw_name = html.unescape(company_name or "").strip().lower()
    stripped = _COMPANY_SUFFIX_RE.sub("", raw_name).strip()
    result: list[str] = []
    for raw in (company_slug, raw_name, stripped):
        raw = (raw or "").strip().lower()
        if not raw:
            continue
        kebab = re.sub(r"[^a-z0-9]+", "-", raw).strip("-")
        flat = re.sub(r"[^a-z0-9]+", "", raw)
        for slug in (kebab, flat):
            if len(slug) >= 2 and slug not in result:
                result.append(slug)
                if len(result) >= 2:
                    return tuple(result)
    return tuple(result)


def confirm_board_identity(
    *,
    company_name: str,
    lead_titles: list[str],
    board_titles: list[str],
    board_company_name: str = "",
) -> tuple[bool, str]:
    """Require company-name metadata or strong title overlap before queueing a slug."""
    norm_lead = _norm_company(company_name)
    norm_board = _norm_company(board_company_name)
    if (
        len(norm_lead) >= 4
        and len(norm_board) >= 4
        and (norm_lead in norm_board or norm_board in norm_lead)
    ):
        return True, f"board_name:{board_company_name}"

    lead_token_sets = [tokens for title in lead_titles if (tokens := _title_tokens(title))]
    for board_title in board_titles:
        board_tokens = _title_tokens(board_title)
        if not board_tokens:
            continue
        for lead_tokens in lead_token_sets:
            overlap = lead_tokens & board_tokens
            ratio = len(overlap) / max(1, min(len(lead_tokens), len(board_tokens)))
            if len(overlap) >= 2 and ratio >= 0.6:
                return True, f"title_overlap:{len(overlap)}/{min(len(lead_tokens), len(board_tokens))}"
    return False, "no_identity_confirmation"


def _extract_posting_url(provider: str, job: dict[str, Any], slug: str, region_instance: str) -> str:
    """Return a real posting URL from an ATS board response."""
    if provider == "greenhouse":
        raw = str(job.get("absolute_url") or "").strip()
        if raw:
            return raw
        job_id = str(job.get("id") or "").strip()
        if job_id.isdigit():
            host = (
                "job-boards.eu.greenhouse.io"
                if region_instance == "eu"
                else "job-boards.greenhouse.io"
            )
            return f"https://{host}/{quote(slug, safe='')}/jobs/{job_id}"
        return ""
    if provider == "ashby":
        raw = str(job.get("jobUrl") or "").strip()
        if raw:
            return raw
        job_id = str(job.get("id") or "").strip()
        if job_id:
            return f"https://jobs.ashbyhq.com/{quote(slug, safe='')}/{quote(job_id, safe='')}"
        return ""
    if provider == "lever":
        raw = str(job.get("hostedUrl") or "").strip()
        if raw:
            return raw
        job_id = str(job.get("id") or "").strip()
        if job_id:
            host = "jobs.eu.lever.co" if region_instance == "eu" else "jobs.lever.co"
            return f"https://{host}/{quote(slug, safe='')}/{quote(job_id, safe='')}"
        return ""
    raise ValueError(f"unsupported ATS resolution provider: {provider}")


def _extract_ats_candidates(text: str, candidate_parser) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    seen: set[str] = set()
    for match in _ATS_URL_RE.findall(text or ""):
        url = match.rstrip(".,;:!?\"'\\")
        candidate = candidate_parser(url)
        if candidate is None:
            continue
        identity = candidate["target_identity"]
        if identity not in seen:
            seen.add(identity)
            candidates.append({**candidate, "discovered_url": url})
    return candidates


def _target_identity_for_slug(provider: str, slug: str, region_instance: str) -> str:
    if provider == "lever":
        return f"lever:{region_instance}:{slug}"
    return f"{provider}:{slug}"


def _registry_company_keys(base_target_identities: set[str]) -> set[str]:
    keys: set[str] = set()
    for identity in base_target_identities:
        parts = identity.split(":")
        token = parts[-1] if parts else identity
        norm = _norm_company(token)
        if norm:
            keys.add(norm)
    return keys


class JobicyDiscovery:
    """Discover new canonical ATS employer boards from Jobicy's free public API."""

    def __init__(
        self,
        client: httpx.Client,
        store: SourceDiscoveryStore,
        *,
        candidate_parser,
        regions: tuple[str, ...] = JOBICY_REGIONS,
        min_poll_interval: timedelta = JOBICY_MIN_POLL_INTERVAL,
        delay_seconds: float = 0.1,
        max_resolution_requests: int = 80,
    ) -> None:
        self.client = client
        self.store = store
        self.candidate_parser = candidate_parser
        self.regions = regions
        self.min_poll_interval = min_poll_interval
        self.delay_seconds = delay_seconds
        self.max_resolution_requests = max_resolution_requests

    def _pause(self) -> None:
        if self.delay_seconds:
            time.sleep(self.delay_seconds)

    def _recently_polled(self, region: str, observed_at: datetime) -> bool:
        cursor = self.store.get_cursor(
            discovery_source=JOBICY_DISCOVERY_SOURCE,
            query_id=region,
        )
        if cursor is None:
            return False
        raw = cursor.get("updated_at")
        if not isinstance(raw, str):
            return False
        try:
            last = datetime.fromisoformat(raw)
        except ValueError:
            return False
        if last.utcoffset() is None:
            return False
        return (observed_at - last.astimezone(UTC)) < self.min_poll_interval

    def _fetch_region_jobs(self, region: str) -> list[dict[str, Any]]:
        response = self.client.get(
            JOBICY_API_URL,
            params={
                "count": JOBICY_PAGE_COUNT,
                "geo": region,
                "industry": JOBICY_INDUSTRY,
            },
        )
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict) or not isinstance(payload.get("jobs"), list):
            raise TypeError(f"Jobicy returned malformed payload for region {region!r}")
        return [item for item in payload["jobs"] if isinstance(item, dict)]

    def _probe_ats_board(
        self, provider: str, slug: str, region_instance: str
    ) -> tuple[list[tuple[str, str]], str] | None:
        encoded = quote(slug, safe="")
        if provider == "greenhouse":
            host = (
                "boards-api.eu.greenhouse.io"
                if region_instance == "eu"
                else "boards-api.greenhouse.io"
            )
            url = f"https://{host}/v1/boards/{encoded}/jobs"
            params = {"content": "false"}
            response = greenhouse_request(
                "GET",
                url,
                {"params": params},
                lambda: self.client.get(url, params=params),
                greenhouse_only=True,
            )
        elif provider == "ashby":
            url = f"https://api.ashbyhq.com/posting-api/job-board/{encoded}"
            response = self.client.get(url, params={"includeCompensation": "false"})
        elif provider == "lever":
            host = "api.eu.lever.co" if region_instance == "eu" else "api.lever.co"
            url = f"https://{host}/v0/postings/{encoded}"
            response = self.client.get(url, params={"mode": "json", "limit": 25})
        else:
            return None

        self._pause()
        if response.status_code != 200:
            return None
        try:
            body = response.json()
        except ValueError:
            return None

        if provider == "greenhouse":
            jobs = body.get("jobs") if isinstance(body, dict) else None
            if not isinstance(jobs, list) or not jobs:
                return None
            meta_name = str((body.get("meta") or {}).get("company") or "")
            entries = [
                (
                    str(job.get("title") or ""),
                    _extract_posting_url(provider, job, slug, region_instance),
                )
                for job in jobs
                if isinstance(job, dict)
            ]
            return entries, meta_name
        if provider == "ashby":
            jobs = body.get("jobs") if isinstance(body, dict) else None
            if not isinstance(jobs, list) or not jobs:
                return None
            entries = [
                (
                    str(job.get("title") or ""),
                    _extract_posting_url(provider, job, slug, region_instance),
                )
                for job in jobs
                if isinstance(job, dict)
            ]
            return entries, ""
        if not isinstance(body, list) or not body:
            return None
        entries = [
            (
                str(job.get("text") or ""),
                _extract_posting_url(provider, job, slug, region_instance),
            )
            for job in body
            if isinstance(job, dict)
        ]
        return entries, ""

    def discover(
        self,
        *,
        base_target_identities: set[str],
        observed_at: datetime,
    ) -> dict[str, Any]:
        totals = Counter()
        local_holds = Counter()
        region_reports: list[dict[str, Any]] = []
        company_leads: dict[str, dict[str, Any]] = {}
        explicit_by_identity: dict[str, dict[str, Any]] = {}
        base_folded = {identity.casefold() for identity in base_target_identities}
        known_company_keys = _registry_company_keys(base_target_identities)
        crawl_id = f"jobicy-{observed_at.strftime('%Y%m%dT%H%M%SZ')}"

        for region in self.regions:
            if self._recently_polled(region, observed_at):
                region_reports.append(
                    {"region": region, "status": "skipped", "reason": "poll_interval"}
                )
                totals["regions_skipped"] += 1
                continue
            try:
                jobs = self._fetch_region_jobs(region)
            except (httpx.HTTPError, ValueError, TypeError) as exc:
                region_reports.append(
                    {"region": region, "status": "failed", "error": str(exc)}
                )
                totals["regions_failed"] += 1
                continue
            self._pause()
            self.store.set_cursor(
                discovery_source=JOBICY_DISCOVERY_SOURCE,
                query_id=region,
                crawl_id=crawl_id,
                page=0,
                pages=1,
                updated_at=observed_at,
            )
            totals["regions_succeeded"] += 1
            region_sw = 0
            region_rejected = 0
            for item in jobs:
                totals["raw_leads"] += 1
                title = html.unescape(str(item.get("jobTitle") or "")).strip()
                company = html.unescape(str(item.get("companyName") or "")).strip()
                company_slug = str(item.get("companySlug") or "").strip().lower()
                listing_url = str(item.get("url") or "").strip()
                if not company or not is_software_lead_title(title):
                    region_rejected += 1
                    totals["rejected_non_software_or_missing_company"] += 1
                    continue
                region_sw += 1
                totals["software_leads"] += 1

                description = str(item.get("jobDescription") or "")
                explicit = _extract_ats_candidates(description, self.candidate_parser)
                if explicit:
                    for candidate in explicit:
                        identity = candidate["target_identity"]
                        if identity.casefold() in base_folded:
                            totals["already_in_frozen_registry"] += 1
                            continue
                        explicit_by_identity.setdefault(
                            identity,
                            {
                                "candidate": candidate,
                                "region": region,
                                "listing_url": listing_url,
                            },
                        )
                    continue

                norm_name = _norm_company(company)
                if not norm_name:
                    continue
                if norm_name in known_company_keys or _norm_company(company_slug) in known_company_keys:
                    totals["companies_already_in_registry"] += 1
                    continue
                entry = company_leads.setdefault(
                    norm_name,
                    {
                        "company": company,
                        "company_slug": company_slug,
                        "titles": [],
                        "regions": set(),
                        "listing_url": listing_url,
                    },
                )
                entry["titles"].append(title)
                entry["regions"].add(region)
                if company_slug and not entry["company_slug"]:
                    entry["company_slug"] = company_slug
                if listing_url and not entry["listing_url"]:
                    entry["listing_url"] = listing_url

            region_reports.append(
                {
                    "region": region,
                    "status": "success",
                    "raw_leads": len(jobs),
                    "software_leads": region_sw,
                    "rejected_leads": region_rejected,
                }
            )

        pending: list[dict[str, Any]] = []
        seen_identities: set[str] = set()
        captured_stamp = observed_at.strftime("%Y%m%d%H%M%S")

        def queue_candidate(candidate: dict[str, Any], *, region: str, listing_url: str, discovered_url: str) -> None:
            identity = candidate["target_identity"]
            if identity in seen_identities or identity.casefold() in base_folded:
                return
            seen_identities.add(identity)
            pending.append(
                {
                    "target_identity": identity,
                    "source": candidate["source"],
                    "coordinates": candidate["coordinates"],
                    "company_hint": candidate["company_hint"],
                    "discovery_source": JOBICY_DISCOVERY_SOURCE,
                    "crawl_id": crawl_id,
                    "query_id": f"{region}|{listing_url}" if listing_url else region,
                    "captured_at": captured_stamp,
                    "discovered_url": discovered_url,
                    "observed_at": observed_at,
                }
            )

        for info in explicit_by_identity.values():
            candidate = info["candidate"]
            queue_candidate(
                candidate,
                region=info["region"],
                listing_url=info["listing_url"],
                discovered_url=candidate["discovered_url"],
            )
            totals["explicit_ats_candidates"] += 1

        requests_made = 0
        for entry in company_leads.values():
            if requests_made >= self.max_resolution_requests:
                totals["companies_deferred_budget"] += 1
                continue
            slugs = candidate_slugs(entry["company"], entry["company_slug"])
            if not slugs:
                continue
            regions = entry["regions"]
            region_label = "europe" if "europe" in regions and "usa" not in regions else "usa"
            probes: list[tuple[str, str, str]] = []
            for provider in ("greenhouse", "ashby", "lever"):
                for slug in slugs:
                    probes.append((provider, slug, "global"))
            if "europe" in regions:
                for provider in ("greenhouse", "lever"):
                    probes.append((provider, slugs[0], "eu"))

            resolved = False
            tried: set[tuple[str, str, str]] = set()
            for provider, slug, instance in probes:
                key = (provider, slug, instance)
                if key in tried or requests_made >= self.max_resolution_requests:
                    continue
                tried.add(key)
                if _target_identity_for_slug(provider, slug, instance).casefold() in base_folded:
                    resolved = True
                    totals["companies_already_in_registry"] += 1
                    break
                requests_made += 1
                try:
                    board = self._probe_ats_board(provider, slug, instance)
                except GreenhouseAttemptDenied as hold:
                    local_holds[hold.phase.value] += 1
                    continue
                except (httpx.HTTPError, ValueError, TypeError):
                    totals["resolution_probe_errors"] += 1
                    continue
                if board is None:
                    continue
                board_entries, board_meta_name = board
                board_titles = [title for title, _ in board_entries]
                confirmed, _ = confirm_board_identity(
                    company_name=entry["company"],
                    lead_titles=entry["titles"],
                    board_titles=board_titles,
                    board_company_name=board_meta_name,
                )
                if not confirmed:
                    totals["slug_collisions_rejected"] += 1
                    continue
                candidate = None
                posting_url = ""
                for _, url in board_entries:
                    if not url:
                        continue
                    parsed = self.candidate_parser(url)
                    if parsed is not None:
                        candidate = parsed
                        posting_url = url
                        break
                if candidate is None:
                    continue
                queue_candidate(
                    candidate,
                    region=region_label,
                    listing_url=entry["listing_url"],
                    discovered_url=posting_url,
                )
                totals["resolved_new_boards"] += 1
                resolved = True
                break
            if not resolved:
                totals["unresolved_companies"] += 1

        new_targets, evidence_rows = self.store.observe_candidates(pending)
        if totals["regions_failed"] and not totals["regions_succeeded"]:
            status = "failed"
        elif totals["regions_failed"]:
            status = "partial"
        elif not totals["regions_succeeded"] and totals["regions_skipped"]:
            status = "skipped"
        else:
            status = "success"

        result: dict[str, Any] = {
            "source": JOBICY_DISCOVERY_SOURCE,
            "status": status,
            "attribution": JOBICY_ATTRIBUTION,
            "freshness_note": "Lead discovery only; Jobicy pubDate is never treated as original posting proof.",
            "regions": region_reports,
            "resolution_requests": requests_made,
            "queued_targets": len(pending),
            "new_targets": new_targets,
            "evidence_rows_inserted": evidence_rows,
            **dict(totals),
        }
        if local_holds:
            result["local_authorization_holds"] = dict(sorted(local_holds.items()))
        return result


def run_job_first_discovery(
    *,
    sources: tuple[str, ...],
    client: httpx.Client,
    store: SourceDiscoveryStore,
    candidate_parser,
    base_target_identities: set[str],
    observed_at: datetime,
    delay_seconds: float = 0.1,
    max_resolution_requests: int = 80,
) -> dict[str, Any]:
    """Run enabled job-first discovery sources with per-source fault isolation."""
    if not sources:
        return {
            "status": "disabled",
            "enabled_sources": [],
            "sources": {},
            "new_targets": 0,
            "evidence_rows_inserted": 0,
        }

    reports: dict[str, Any] = {}
    new_targets = 0
    evidence_rows = 0
    failed = 0
    succeeded = 0
    skipped = 0

    for source in sources:
        if source != "jobicy":
            reports[source] = {"status": "failed", "error": f"unsupported source: {source}"}
            failed += 1
            continue
        try:
            report = JobicyDiscovery(
                client,
                store,
                candidate_parser=candidate_parser,
                delay_seconds=delay_seconds,
                max_resolution_requests=max_resolution_requests,
            ).discover(
                base_target_identities=base_target_identities,
                observed_at=observed_at,
            )
        except Exception as exc:  # noqa: BLE001 - isolate one source from the rest
            reports[source] = {"status": "failed", "error": str(exc)}
            failed += 1
            continue
        reports[source] = report
        new_targets += int(report.get("new_targets", 0))
        evidence_rows += int(report.get("evidence_rows_inserted", 0))
        status = report.get("status")
        if status == "failed":
            failed += 1
        elif status == "partial":
            failed += 1
            succeeded += 1
        elif status == "skipped":
            skipped += 1
        else:
            succeeded += 1

    if failed and not succeeded:
        overall = "failed"
    elif failed:
        overall = "partial"
    elif skipped and not succeeded:
        overall = "skipped"
    else:
        overall = "success"

    return {
        "status": overall,
        "enabled_sources": list(sources),
        "sources": reports,
        "new_targets": new_targets,
        "evidence_rows_inserted": evidence_rows,
    }
