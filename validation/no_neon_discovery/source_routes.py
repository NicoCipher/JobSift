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
OPTIONAL = frozenset({"pinpoint", "breezy"})
CAP = (
    {source: CAPS[source] for source in CORE} | dict.fromkeys(OPTIONAL, 4)
    | dict.fromkeys(EUROPE_BOARD_URLS, 1)
)


def existing_readers(
    catalog, brief, now, *, core=collect_review, optional=collect_optional,
    europe=collect_europe_review, europe_get=_europe_get, verified_inputs=None,
):
    """Return routes and their existing maximum HTTP attempts, without rebuilding collectors."""
    for identity, (source, route) in catalog.items():
        if source in CORE:
            valid = (isinstance(route, ProductionTarget) and route.source == source
                     and route.target_identity.casefold() == identity)
        elif source in OPTIONAL:
            valid = isinstance(route, SourceTarget) and identity == f"{source}:{route.board_id}"
        elif source in EUROPE_BOARD_URLS:
            valid = (route == EUROPE_BOARD_URLS[source]
                     and identity == f"{source}:{urlsplit(route).hostname}")
        else:
            valid = False
        if not valid:
            raise ValueError("route is not supported for isolated ranking")

    active = {value[0] for value in catalog.values()}

    def reader(source):
        def call(identity, ceiling):
            board_source, route = catalog[identity]
            if board_source != source or ceiling != CAP[source]:
                raise ValueError("collector must receive its existing capped budget")
            if source in CORE:
                report = core(route, brief, now)
            elif source in OPTIONAL:
                report = optional(source, brief, now, approved_boards={source: route})
            else:
                report = europe(source, now, get=europe_get)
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
        source: CAP[source] for source in sorted(active)
    }
