"""Scoped public Recruitee calendar-day publication and open exact form evidence.

No inferred exact publication time; no wider board scan, token, POST or default
activation. Only known ID/content aliases can be checked: no assertion of
unknown parent-vacancy lineage. Public HTML/form bodies stay in memory.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import UTC, date, datetime, time, timedelta

import httpx

from job_scout.application_proof import _ApplicationForm
from job_scout.domain.models import Job, MatchDecision, RemoteStatus, UnknownEligibilityPolicy
from job_scout.exact_jobposting_page import _ExactPage, _unique_pairs
from job_scout.matching.matcher import match_job
from job_scout.normalization.core import html_to_text
from job_scout.normalization.country_codes import country_name
from job_scout.recruitee_identity import _GUID, exact_recruitee_coordinates, numeric_id
from job_scout.workable_private_review import _region_scope

_MAX_BODY = 2 * 1024 * 1024


def civil_publication_interval(day_text: str, observed_at: datetime, *, post_response_observation=False):
    """Unknown-zone civil day; clip only using a trusted post-response observation."""
    if not isinstance(day_text, str) or not isinstance(observed_at, datetime) or observed_at.utcoffset() is None:
        return None
    try:
        day = date.fromisoformat(day_text)
        if day.isoformat() != day_text:
            return None
        midnight = datetime.combine(day, time.min, UTC)
        earliest = midnight - timedelta(hours=14)
        latest = midnight + timedelta(hours=36, microseconds=-1)
        if post_response_observation:
            latest = min(latest, observed_at.astimezone(UTC))
        return (earliest, latest) if earliest <= observed_at and earliest <= latest else None
    except (ValueError, OverflowError):
        return None


class _Page(_ExactPage):
    def __init__(self):
        super().__init__()
        self.apps = []
        self.integration_ids = []
        self.script = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "script":
            self.script = []
        if tag == "div" and "data-props" in a:
            if len(a) != len(attrs):
                raise ValueError("ambiguous hydrated app")
            if not isinstance(a["data-props"], str) or len(a["data-props"]) > _MAX_BODY:
                raise ValueError("invalid hydrated app")
            obj = json.loads(a["data-props"], object_pairs_hook=_unique_pairs)
            if isinstance(obj, dict) and "appConfig" in obj:
                self.apps.append(obj["appConfig"])
        super().handle_starttag(tag, attrs)

    def handle_data(self, data):
        if self.script is not None:
            self.script.append(data)
        super().handle_data(data)

    def handle_endtag(self, tag):
        if tag == "script" and self.script is not None:
            script = "".join(self.script)
            self.script = None
            if "window.recruitee.customIntegrationsApi" in script:
                companies = re.findall(r'\bcompanyId"?\s*:\s*([1-9][0-9]{0,19})\b', script)
                offers = re.findall(r'\bofferId"?\s*:\s*([1-9][0-9]{0,19})\b', script)
                if len(companies) != 1 or len(offers) != 1:
                    raise ValueError("ambiguous public integration identity")
                self.integration_ids.append((companies[0], offers[0]))
        super().handle_endtag(tag)


def _identity(offer):
    if not isinstance(offer, dict):
        return None
    internal, external = numeric_id(offer.get("id")), numeric_id(offer.get("externalId"))
    guid, page, slug = offer.get("guid"), numeric_id(offer.get("offerDetailsPageId")), offer.get("slug")
    if (
        internal is None or external is None or page is None
        or not isinstance(guid, str) or not _GUID.fullmatch(guid) or not isinstance(slug, str)
        or offer.get("status") != "published" or offer.get("remote") is not True
        or offer.get("hybrid") is not False or offer.get("onSite") is not False
    ):
        return None
    return internal, external, guid, page, slug


def _capture(raw, *, board, slug):
    try:
        parser = _Page()
        parser.feed(raw.decode("utf-8")); parser.close()
        if parser.chunk is not None or len(parser.jobs) != 1 or len(parser.apps) != 1:
            return None
        app, detail = parser.apps[0], parser.jobs[0]
        if not isinstance(app, dict):
            return None
        site, page, offer = app.get("site"), app.get("page"), app.get("offer")
        identity = _identity(offer)
        if identity is None or identity[-1] != slug:
            return None
        internal, external, guid, page_id, _ = identity
        if (
            not isinstance(site, dict) or not isinstance(page, dict)
            or site.get("host") != f"{board}.recruitee.com" or site.get("subdomain") != board
            or numeric_id(site.get("externalId")) is None
            or parser.integration_ids != [(numeric_id(site.get("externalId")), internal)]
            or numeric_id(page.get("id")) != page_id or page.get("status") != "published"
            or page.get("visibility") != "public" or page.get("type") != "offer_details"
            or any(app.get(k) not in (None, False) for k in (
                "isApplicationFormApplicationDisabled", "isOfferAtsPreview", "isOfferMockFallbackAllowed"))
        ):
            return None
        rows = app.get("offers")
        if not isinstance(rows, list) or len(rows) > 1000:
            return None
        related = [row for row in rows if isinstance(row, dict) and (
            numeric_id(row.get("id")) == internal or numeric_id(row.get("externalId")) == external
            or row.get("guid") == guid or row.get("slug") == slug
        )]
        if len(related) != 1 or _identity(related[0]) != identity:
            return None
        identifier, organization = detail.get("identifier"), detail.get("hiringOrganization")
        company = site.get("name")
        if (
            not isinstance(identifier, dict) or identifier.get("@type") != "PropertyValue"
            or numeric_id(identifier.get("value")) != external or identifier.get("name") != company
            or not isinstance(company, str) or not company.strip()
            or not isinstance(organization, dict) or organization.get("name") != company
            or detail.get("jobLocationType") != "TELECOMMUTE"
            or detail.get("validThrough") not in (None, "")
        ):
            return None
        countries = detail.get("applicantLocationRequirements")
        if not isinstance(countries, list) or not 1 <= len(countries) <= 40:
            return None
        names = set()
        for row in countries:
            if not isinstance(row, dict) or row.get("@type") != "Country" or not isinstance(row.get("name"), str):
                return None
            name = country_name(row["name"])
            if not name:
                return None
            names.add(name)
        title, body = detail.get("title"), detail.get("description")
        if not isinstance(title, str) or not title.strip() or not isinstance(body, str) or not html_to_text(body):
            return None
        return {
            "company_id": numeric_id(site["externalId"]), "internal_id": internal,
            "external_id": external, "guid": guid, "page_id": page_id, "slug": slug,
            "company": company, "title": title, "description": html_to_text(body),
            "countries": tuple(sorted(names)), "date_posted": detail.get("datePosted"),
        }
    except (ValueError, TypeError, UnicodeError, RecursionError):
        return None


def _get(client, url):
    try:
        request = httpx.Request("GET", url, headers={"Accept": "text/html", "Accept-Encoding": "identity"})
        response = client.send(request, stream=True, follow_redirects=False, auth=None)
        try:
            if response.status_code in (403, 429) or response.status_code >= 500 or "retry-after" in response.headers:
                return "retry", None
            if response.status_code in (404, 410):
                return "closed", None
            if (
                response.status_code != 200 or str(response.url) != url or response.history
                or response.headers.get("content-type", "").split(";")[0].strip().lower() != "text/html"
                or response.headers.get("content-encoding", "identity").strip().lower() != "identity"
                or "content-range" in response.headers
            ):
                return "unavailable", None
            lengths = response.headers.get_list("content-length")
            if lengths and (len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdecimal()
                            or len(lengths[0]) > 8 or not 0 < int(lengths[0]) <= _MAX_BODY
                            or "transfer-encoding" in response.headers):
                return "unavailable", None
            body = bytearray()
            for chunk in response.iter_bytes():
                if len(body) + len(chunk) > _MAX_BODY:
                    return "unavailable", None
                body.extend(chunk)
            if not body or lengths and len(body) != int(lengths[0]):
                return "unavailable", None
            return "ok", bytes(body)
        finally:
            response.close()
    except (httpx.HTTPError, ValueError):
        return "retry", None


def recruitee_history_hold(c, job, *, batch_id=None):
    """Known exact IDs/content/slug conflict only; no unknown lineage assertion."""
    raw = job.raw_metadata
    fields = ("company_id", "internal_id", "external_id", "guid", "content_identity", "date_posted")
    if any(not isinstance(raw.get(k), str) for k in fields):
        return True
    pg = getattr(c, "is_postgres", False)
    def field(k):
        return f"payload_json::jsonb->'raw_metadata'->>'{k}'" if pg else f"json_extract(payload_json,'$.raw_metadata.{k}')"
    rows = c.execute(
        "SELECT source_board_id,source_job_id,lifecycle,content_fingerprint," +
        ",".join(f"{field(k)} AS {k}" for k in fields) +
        f" FROM jobs WHERE source='recruitee' AND (source_board_id=? OR {field('company_id')}=?) AND "
        f"(source_job_id=? OR {field('internal_id')}=? OR {field('external_id')}=? "
        f"OR {field('guid')}=? OR {field('content_identity')}=?)",
        (job.source_board_id, raw["company_id"], job.source_job_id, raw["internal_id"], raw["external_id"], raw["guid"], raw["content_identity"]),
    ).fetchall()
    for row in rows:
        if (row["source_board_id"] != job.source_board_id or row["source_job_id"] != job.source_job_id or row["content_fingerprint"] != job.content_fingerprint
                or row["lifecycle"] in {"closed", "possibly_closed"}
                or any(row[k] != raw[k] for k in fields)):
            return True
    if c.execute("SELECT 1 FROM job_identity_ledger WHERE source='recruitee' AND source_board_id=? "
                 "AND source_job_id=? AND was_delivered=1", (job.source_board_id, job.source_job_id)).fetchone():
        return True
    if pg:
        relation = ("daily_batches b CROSS JOIN LATERAL jsonb_array_elements(COALESCE("
                    "NULLIF(b.request_json::jsonb->'employer_publication_proofs','null'::jsonb),'[]'::jsonb)) AS proof(value)")
        expr = lambda k: f"proof.value->>'{k}'"
    else:
        relation = "daily_batches b JOIN json_each(b.request_json,'$.employer_publication_proofs') proof"
        expr = lambda k: f"json_extract(proof.value,'$.{k}')"
    query = (
        "SELECT b.batch_id,b.status,b.export_after_sha256," +
        ",".join(f"{expr(k)} AS {k}" for k in ("board", "provider_posting_id", "content_fingerprint", *fields)) +
        f" FROM {relation} WHERE b.selected_count>0 AND {expr('source')}='recruitee' AND ({expr('board')}=? OR {expr('company_id')}=?) "
        f"AND EXISTS (SELECT 1 FROM daily_batch_items i WHERE i.batch_id=b.batch_id AND i.representative_job_id={expr('job_id')}) "
        f"AND ({expr('provider_posting_id')}=? OR {expr('internal_id')}=? OR {expr('external_id')}=? "
        f"OR {expr('guid')}=? OR {expr('content_identity')}=?)"
    )
    for row in c.execute(query, (job.source_board_id, raw["company_id"], job.source_job_id, raw["internal_id"], raw["external_id"],
                                 raw["guid"], raw["content_identity"])):
        if row["batch_id"] == batch_id:
            continue
        if (row["board"] != job.source_board_id or row["provider_posting_id"] != job.source_job_id or row["content_fingerprint"] != job.content_fingerprint
                or row["status"] == "delivered" or row["export_after_sha256"] is not None
                or any(row[k] != raw[k] for k in fields)):
            return True
    return False


def verify_recruitee_publication(
    lead, brief, *, now, client, repository, authorized_boards, remaining_requests, observation_clock=None,
):
    """Two bounded exact GETs, no permission to persist until caller stages proof."""
    from job_scout.posting_freshness import RecruiteePublicationProof
    scope = _region_scope(brief)
    url = lead.private_review_url
    coord = exact_recruitee_coordinates(url)
    from job_scout.recruitee_board_publication import RecruiteeBoardLead

    board_lead = type(lead) is RecruiteeBoardLead
    if board_lead:
        supplied_id = numeric_id(lead.provider_posting_id)
        if (coord is None or coord[0] != lead.board or coord[0] not in authorized_boards
                or scope is None or scope[0] != lead.region or lead.source_platform != "recruitee"
                or supplied_id is None or numeric_id(lead.company_id) is None or now.utcoffset() is None):
            return "identity_unproven", 0, None, None
    else:
        index = lead.source_posting_evidence
        check = index.get("latest_application_check")
        outcome = check.get("result") if isinstance(check, dict) else None
        supplied_id = numeric_id(index.get("source_posting_id"))
        if (
            coord is None or coord[0] not in authorized_boards or scope is None or scope[0] != lead.region
            or lead.source_platform != "recruitee" or lead.rejection_reason != "unsupported_source"
            or lead.ats_candidate is not None or index.get("source_platform") != "recruitee"
            or supplied_id is None or supplied_id != lead.provider_posting_id
            or index.get("posting_status") != "listed" or index.get("known_index_contradiction") is True
            or outcome not in (None, "available", "unknown", "unchecked")
            or index.get("observed_work_arrangement") != "remote" or now.utcoffset() is None
        ):
            return "identity_unproven", 0, None, None
    if remaining_requests < 2:
        return "budget_held", 0, None, None
    status, body = _get(client, url)
    if body is None:
        return status, 1, None, None
    board, slug = coord
    capture = _capture(body, board=board, slug=slug)
    if (capture is None or supplied_id not in (capture["internal_id"], capture["external_id"])
            or board_lead and (capture["company_id"] != lead.company_id
                               or capture["title"].strip().casefold() != lead.title.strip().casefold())):
        return "identity_unproven", 1, None, None
    interval = civil_publication_interval(capture["date_posted"], now)
    if interval is None:
        return "publication_unknown", 1, None, None
    max_age = timedelta(hours=min(brief.posting_freshness.max_age_hours or 72, 72))
    if interval[0] < now - max_age:
        return ("stale_posting" if interval[1] < now - max_age else "publication_cutoff_uncertain"), 1, None, None
    if observation_clock is None and interval[1] > now:
        return "publication_future_uncertain", 1, None, None
    if not set(capture["countries"]) & {country_name(code) for code in scope[1]}:
        return "rejected_brief", 1, None, None
    # Vendor's exact same-offer application route, never a generic apply URL.
    # The form response must repeat the official employer/offer identity.
    application = url + "/c/new"
    content_identity = hashlib.sha256(capture["description"].encode()).hexdigest()
    meta = {k: capture[k] for k in ("company_id", "internal_id", "external_id", "guid", "page_id", "slug", "date_posted")}
    meta.update(content_identity=content_identity, page_sha256=hashlib.sha256(body).hexdigest(),
                applicant_countries=list(capture["countries"]), organization=capture["company"], review_only=True)
    fingerprint = hashlib.sha256(json.dumps([meta["company_id"], capture["title"], content_identity,
                                             capture["countries"]], separators=(",", ":")).encode()).hexdigest()
    job = Job(
        id=str(uuid.uuid5(uuid.NAMESPACE_URL, f"recruitee:{board}:{slug}")),
        source="recruitee", source_job_id=slug, source_board_id=board, title=capture["title"],
        company=capture["company"], job_url=url, canonical_url=url, apply_url=application,
        eligible_countries=set(capture["countries"]), remote_status=RemoteStatus.REMOTE,
        location_text="; ".join(capture["countries"]), description_text=capture["description"],
        posted_at=None, discovered_at=now, last_seen_at=now, content_fingerprint=fingerprint,
        raw_metadata=meta,
    )
    if match_job(job, brief).decision is not MatchDecision.STRONG_MATCH:
        return "rejected_brief", 1, None, None
    with repository.connect() as c:
        if recruitee_history_hold(c, job):
            return "known_edit_or_contradiction", 1, None, None
    status, form = _get(client, application)
    if form is None:
        return status, 2, None, None
    if _capture(form, board=board, slug=slug) != capture:
        return "identity_unproven", 2, None, None
    try:
        parser = _ApplicationForm(job, application)
        parser.feed(form.decode("utf-8")); parser.close()
        if parser.status() != "visible_application_controls":
            return parser.status(), 2, None, None
    except (ValueError, UnicodeError, RecursionError):
        return "form_controls_unproven", 2, None, None
    # A run-start timestamp precedes its HTTP response. Only an explicitly
    # supplied trusted post-response clock can constrain the day upper bound;
    # otherwise the complete day must already be within the window.
    observed_at = observation_clock() if observation_clock is not None else now
    if not isinstance(observed_at, datetime) or observed_at.utcoffset() is None or observed_at < now:
        return "publication_clock_unproven", 2, None, None
    interval = civil_publication_interval(
        capture["date_posted"], observed_at, post_response_observation=observation_clock is not None,
    )
    if interval is None or interval[1] > observed_at:
        return "publication_future_uncertain", 2, None, None
    if interval[0] < observed_at - max_age:
        return "publication_cutoff_uncertain", 2, None, None
    job = job.model_copy(update={"discovered_at": observed_at, "last_seen_at": observed_at, "raw_metadata": {
        **meta, "review_only": False, "form_sha256": hashlib.sha256(form).hexdigest(),
    }})
    proof = RecruiteePublicationProof(
        job_id=job.id, board=board, provider_posting_id=slug, canonical_url=url,
        content_fingerprint=fingerprint, content_identity=content_identity,
        company_id=meta["company_id"], internal_id=meta["internal_id"], external_id=meta["external_id"],
        guid=meta["guid"], page_id=meta["page_id"], date_posted=meta["date_posted"],
        earliest_possible=interval[0], latest_possible=interval[1], verified_at=observed_at,
        post_response_observation=observation_clock is not None,
        application_url=application, page_sha256=meta["page_sha256"],
        form_sha256=job.raw_metadata["form_sha256"],
    )
    if not proof.matches(job):
        return "identity_unproven", 2, None, None
    return "employer_calendar_publication_verified", 2, job, proof


def stage_recruitee_publication(repository, job, brief, proof, *, now):
    from job_scout.posting_freshness import delivery_posting_freshness_disposition
    match = match_job(job, brief)
    if match.decision is not MatchDecision.STRONG_MATCH or delivery_posting_freshness_disposition(
        job=job, proof=proof, require_original_proof=True, max_age_hours=72,
        unknown_policy=UnknownEligibilityPolicy.REJECT, evaluated_at=now,
    ) is not None:
        return False
    with repository.connect() as c:
        c.execute("BEGIN IMMEDIATE")
        if recruitee_history_hold(c, job):
            return False
        repository._upsert_jobs_in_connection(c, (job,), now.isoformat())
        c.execute("INSERT OR REPLACE INTO job_matches VALUES (?, ?, ?, ?, ?, ?, ?, ?)", repository._match_row(match))
    return True
