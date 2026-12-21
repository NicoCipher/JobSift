"""Translate existing review adapters into a common, strictly scoped check result."""

from datetime import datetime
from urllib.parse import urlsplit

from job_scout.domain.models import SourceTarget
from job_scout.production_registry import ProductionTarget
from validation.no_neon_discovery.europe import EUROPE_BOARD_URLS, collect_europe_review
from validation.no_neon_discovery.optional import collect_optional
from validation.no_neon_discovery.search import CAPS, _europe_get, collect_review
from validation.no_neon_discovery.source_cycle import BoardRead
from validation.no_neon_discovery.source_evidence import verified_board_yield

CORE = frozenset({"greenhouse", "ashby", "lever", "smartrecruiters", "workable"})
MANUAL_CORE = frozenset({"workday"})
OPTIONAL = frozenset({"pinpoint", "breezy"})
MANUAL_OPTIONAL = frozenset({"gem"})
CAP = (
    {source: CAPS[source] for source in CORE} | dict.fromkeys(OPTIONAL, 4)
    | dict.fromkeys(EUROPE_BOARD_URLS, 1)
)
ALL_CAP = CAP | {"workday": CAPS["workday"], "gem": 4}
ALL_CORE = CORE | MANUAL_CORE
ALL_OPTIONAL = OPTIONAL | MANUAL_OPTIONAL


def identity_match(source, host, route):
    if source == "personio":
        return route == f"https://{host}/xml?language=en"
    if source == "teamtailor":
        return route == f"https://{host}/jobs.rss"
    if source == "recruitee":
        return route == f"https://{host}/api/feeds/offers.xml"
    return False


def existing_readers(
    catalog, brief, now, *, core=collect_review, optional=collect_optional,
    europe=collect_europe_review, europe_get=_europe_get, verified_inputs=None,
    on_review_report=None,
):
    """Return routes and their existing maximum HTTP attempts, without rebuilding collectors."""
    for identity, (source, route) in catalog.items():
        if source in ALL_CORE:
            valid = (
                (isinstance(route, ProductionTarget) and route.source == source
                 and route.target_identity.casefold() == identity)
                or (source == "workable" and isinstance(route, SourceTarget)
                    and identity == f"workable:{route.board_id.casefold()}")
            )
        elif source in ALL_OPTIONAL:
            valid = isinstance(route, SourceTarget) and identity == f"{source}:{route.board_id}"
        elif source in EUROPE_BOARD_URLS:
            host = urlsplit(route).hostname if isinstance(route, str) else None
            valid = (
                isinstance(route, str) and host is not None
                and identity == f"{source}:{host.casefold()}"
                and (route == EUROPE_BOARD_URLS[source] or identity_match(source, host, route))
            )
        else:
            valid = False
        if not valid:
            raise ValueError("route is not supported for isolated ranking")

    active = {value[0] for value in catalog.values()}

    def reader(source):
        def call(identity, ceiling):
            board_source, route = catalog[identity]
            if board_source != source or ceiling != ALL_CAP[source]:
                raise ValueError("collector must receive its existing capped budget")
            if source in ALL_CORE:
                report = core(route, brief, now)
            elif source in ALL_OPTIONAL:
                report = optional(source, brief, now, approved_boards={source: route})
            else:
                if route == EUROPE_BOARD_URLS[source]:
                    report = europe(source, now, get=europe_get)
                else:
                    report = europe(source, now, get=europe_get, board_url=route)
            if on_review_report is not None:
                on_review_report(source, identity, report)
            state = report["status"]
            status = (
                "success" if state in {"success", "reviewed_not_delivery_verified"}
                else "rate_limited" if state == "rate_limited"
                else "partial" if state.startswith("partial") else "failed"
            )
            hint = report.get("retry_not_before")
            evidence = ()
            if verified_inputs is not None and status == "success":
                jobs, proofs, accepting = verified_inputs(identity)
                evidence = verified_board_yield(
                    identity, jobs, brief, now=now, proofs=proofs, accepting_jobs=accepting,
                )
            return BoardRead(
                report["requests"], status, datetime.fromisoformat(hint) if hint else None, evidence,
            )
        return call

    return {source: reader(source) for source in sorted(active)}, {
        source: ALL_CAP[source] for source in sorted(active)
    }
