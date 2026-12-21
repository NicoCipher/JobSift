"""Run the existing ranked board path without new-company or job-first dependencies."""

from urllib.parse import urlsplit

from job_scout.production_registry import ProductionTarget, load_production_registry
from validation.no_neon_discovery.board_plan import ALL_PROVIDERS, PROVIDERS
from validation.no_neon_discovery.employer_intake import inspect_employer_page
from validation.no_neon_discovery.europe import EUROPE_BOARD_URLS
from validation.no_neon_discovery.optional import CONTROL_BOARDS
from validation.no_neon_discovery.provider_routing import parse_review_board_url
from validation.no_neon_discovery.source_cycle import DiscoveryRead, run_source_cycle
from validation.no_neon_discovery.source_routes import (
    ALL_CAP,
    ALL_CORE,
    ALL_OPTIONAL,
    CAP,
    CORE,
    OPTIONAL,
    existing_readers,
)


def known_catalog(registry_path, *, include_manual=False):
    """Reuse the pinned registry and explicit review controls, never admit new boards."""
    catalog = {}
    held = set()
    allowed_core = ALL_CORE if include_manual else CORE
    allowed_optional = ALL_OPTIONAL if include_manual else OPTIONAL

    def append(source, target, identity):
        key = identity.casefold()
        if key in held:
            return
        if key in catalog and catalog[key] != (source, target):
            # Exact casing matters to the provider. Do not guess or check both.
            catalog.pop(key)
            held.add(key)
            return
        catalog[key] = source, target

    for route in load_production_registry(registry_path).targets:
        if route.source in allowed_core:
            append(route.source, route, route.target_identity)
    for board in ("flosum", "lawnstarter", "methods", "moneyfarm"):
        key = f"workable:{board}"
        if key not in catalog:
            append("workable", ProductionTarget(
                source="workable", target_identity=key, coordinates={"board": board},
                company_hint=board,
            ), key)
    if not any(pair[0] == "smartrecruiters" for pair in catalog.values()):
        key = "smartrecruiters:servicenow"
        append("smartrecruiters", ProductionTarget(
            source="smartrecruiters", target_identity=key,
            coordinates={"board": "ServiceNow"}, company_hint="ServiceNow",
        ), key)
    for source in sorted(allowed_optional):
        target = CONTROL_BOARDS[source]
        append(source, target, f"{source}:{target.board_id}")
    for source, url in EUROPE_BOARD_URLS.items():
        append(source, url, f"{source}:{urlsplit(url).hostname}")
    return catalog, tuple(sorted(held))


def _attach_review_reports(result, captured):
    boards = []
    for row in result["boards"]:
        extra = captured.get(row["board"], {})
        boards.append(
            row
            | {
                **({"review_only": extra["review_only"]} if extra.get("review_only") else {}),
                **(
                    {"retry_not_before": extra["retry_not_before"]}
                    if extra.get("retry_not_before") else {}
                ),
                **(
                    {"review_gap_counts": extra["review_gap_counts"]}
                    if extra.get("review_gap_counts") else {}
                ),
            }
        )
    return result | {"boards": boards}


def _build_readers(make_readers, active, brief, now, on_review_report):
    import inspect

    if "on_review_report" in inspect.signature(make_readers).parameters:
        return make_readers(active, brief, now, on_review_report=on_review_report)
    return make_readers(active, brief, now)


def run_known_review(
    history, *, registry_path, brief, now, run, enabled, request_budget,
    make_readers=existing_readers, include_manual=False,
):
    """Read one due board per enabled provider, using known routes and no discovery."""
    allowed_providers = ALL_PROVIDERS if include_manual else PROVIDERS
    allowed_cap = ALL_CAP if include_manual else CAP
    if (
        not enabled or not set(enabled) <= set(allowed_cap)
        or type(request_budget) is not int or not 1 <= request_budget <= sum(allowed_cap.values())
    ):
        raise ValueError("invalid known-board review scope")
    catalog, held = known_catalog(registry_path, include_manual=include_manual)
    active = {identity: pair for identity, pair in catalog.items() if pair[0] in enabled}
    captured = {}

    def record(source, identity, report):
        captured[identity] = report

    readers, costs = _build_readers(make_readers, active, brief, now, record)
    if set(readers) != set(enabled) or any(costs.get(source) != allowed_cap[source] for source in enabled):
        raise ValueError("enabled provider has no reviewed route or known budget")
    history.stage_boards(
        ((source, identity) for identity, (source, _) in active.items()),
        first_due=now, allowed_providers=allowed_providers,
    )
    result = run_source_cycle(
        history, run=run, now=now, discover=None, readers=readers, per_board_request_cost=costs,
        sources={identity: source for identity, (source, _) in catalog.items()},
        provider_caps=dict.fromkeys(enabled, 1), total_requests=request_budget, discovery_requests=0,
        allowed_providers=allowed_providers,
    )
    return _attach_review_reports(result, captured) | {
        "mode": "isolated_known_board_review", "configured_providers": sorted(enabled),
        "held_ambiguous_board_count": sum(key.split(":", 1)[0] in enabled for key in held),
    }


def run_combined_review(
    history,
    *,
    registry_path,
    brief,
    now,
    run,
    enabled=ALL_PROVIDERS,
    request_budget=None,
    board_urls=(),
    employer_pages=(),
    http=None,
    make_readers=existing_readers,
):
    """Run bounded new-board discovery alongside ranked known-board checks in one budget."""
    allowed_providers = ALL_PROVIDERS
    if (
        not enabled or not set(enabled) <= allowed_providers
        or len(board_urls) > 3 or len(employer_pages) > 3
    ):
        raise ValueError("invalid combined review scope")
    if employer_pages and http is None:
        raise ValueError("employer page discovery requires an explicit HTTP client")
    max_budget = sum(ALL_CAP[source] for source in enabled) + len(employer_pages)
    if request_budget is None:
        request_budget = max_budget
    if type(request_budget) is not int or not 1 <= request_budget <= 1_200:
        raise ValueError("invalid combined review request budget")

    catalog, held = known_catalog(registry_path, include_manual=True)
    routes = {identity: pair for identity, pair in catalog.items() if pair[0] in enabled}
    discovered_ids = []
    discovery_reasons = {}
    discovery_requests = len(employer_pages)

    for url in board_urls:
        parsed = parse_review_board_url(url)
        if parsed is None or parsed.source not in enabled:
            raise ValueError("candidate board URL is outside the agreed review providers")
        if parsed.identity not in routes:
            routes[parsed.identity] = (parsed.source, parsed.route)
            discovered_ids.append(parsed.identity)

    def discover(cap):
        used = 0
        found = list(discovered_ids)
        status = "success" if found or not employer_pages else "skipped"
        had_failure = False
        for page in employer_pages:
            if used >= cap:
                status = "partial"
                had_failure = True
                break
            intake = inspect_employer_page(page, client=http)
            used += intake.requests
            if intake.reason:
                discovery_reasons[page.vetted_host] = intake.reason
            if intake.status != "success":
                status = "partial"
                had_failure = True
                continue
            if not had_failure:
                status = "success"
            if intake.route is not None and intake.source in enabled and intake.identity:
                if intake.identity not in routes:
                    routes[intake.identity] = (intake.source, intake.route)
                if intake.identity not in found:
                    found.append(intake.identity)
        if status != "success":
            found = []
        return DiscoveryRead(used, status, tuple(found))

    captured = {}

    def record(source, identity, report):
        captured[identity] = report

    # Ensure discovered board routes exist in readers before run_source_cycle plans.
    # For static board_urls we add them before building readers; employer_pages add
    # inside discover(), so pre-register via a thin delegating reader when pages exist.
    static_active = dict(routes)
    if employer_pages:
        active_caps = {source: ALL_CAP[source] for source in sorted(enabled)}

        def dynamic_reader(source):
            def call(identity, ceiling):
                sub_readers, sub_costs = _build_readers(
                    make_readers, {identity: routes[identity]}, brief, now, record,
                )
                if sub_costs[source] != ceiling:
                    raise ValueError("collector must receive its existing capped budget")
                return sub_readers[source](identity, ceiling)
            return call

        readers = {source: dynamic_reader(source) for source in sorted(enabled)}
        costs = active_caps
    else:
        readers, costs = _build_readers(make_readers, static_active, brief, now, record)

    history.stage_boards(
        ((source, identity) for identity, (source, _) in catalog.items() if source in enabled),
        first_due=now, allowed_providers=allowed_providers,
    )
    # Use a live mapping so dynamically discovered employer boards resolve cleanly.
    all_sources = {identity: source for identity, (source, _) in routes.items()}
    if employer_pages:
        from validation.no_neon_discovery.board_plan import plan_with_request_budget

        # Validate the cycle budget before any external discovery HTTP request.
        plan_with_request_budget(
            history.evidence(now), now,
            provider_caps=dict.fromkeys(enabled, 1), request_cost=costs,
            total_requests=request_budget, discovery_requests=discovery_requests,
            allowed_providers=allowed_providers,
        )
        disc = discover(discovery_requests)
        for identity in disc.board_identities:
            all_sources[identity] = routes[identity][0]
        result = run_source_cycle(
            history, run=run, now=now,
            discover=lambda _: disc,
            sources=all_sources, readers=readers, per_board_request_cost=costs,
            provider_caps=dict.fromkeys(enabled, 1),
            total_requests=request_budget, discovery_requests=discovery_requests,
            allowed_providers=allowed_providers,
        )
    else:
        result = run_source_cycle(
            history, run=run, now=now,
            discover=(lambda _: DiscoveryRead(0, "success", tuple(dict.fromkeys(discovered_ids))))
            if discovered_ids else None,
            sources=all_sources, readers=readers, per_board_request_cost=costs,
            provider_caps=dict.fromkeys(enabled, 1),
            total_requests=request_budget, discovery_requests=0,
            allowed_providers=allowed_providers,
        )
    return _attach_review_reports(result, captured) | {
        "mode": "isolated_known_board_review",
        "configured_providers": sorted(enabled),
        "held_ambiguous_board_count": sum(key.split(":", 1)[0] in enabled for key in held),
        **({"discovery_reasons": discovery_reasons} if discovery_reasons else {}),
    }


def main():
    """One explicit review-only run with disposable local state."""
    import argparse
    import json
    from datetime import UTC, datetime
    from pathlib import Path
    from tempfile import TemporaryDirectory

    from job_scout.search_brief import load_search_brief
    from validation.no_neon_discovery.board_history import BoardHistory
    from validation.no_neon_discovery.search import BRIEF, DEFAULT_REGISTRY

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--include-manual-providers", action="store_true")
    parser.add_argument("--board-url", action="append", default=[])
    parser.add_argument("--history-db", type=Path, default=None)
    parser.add_argument("--run-id", default="manual-known-board-review")
    parser.add_argument("--request-budget", type=int, default=None)
    args = parser.parse_args()

    enabled = set(ALL_CAP) if args.include_manual_providers else set(CAP)
    max_budget = sum(ALL_CAP[s] for s in enabled)
    budget = max_budget if args.request_budget is None else args.request_budget
    if not 1 <= budget <= max_budget:
        parser.error("request budget outside known-board review bounds")

    def execute(db_path):
        history = BoardHistory(db_path)
        if args.board_url:
            return run_combined_review(
                history, registry_path=DEFAULT_REGISTRY, brief=load_search_brief(BRIEF),
                now=datetime.now(UTC), run=args.run_id, enabled=enabled,
                request_budget=budget, board_urls=args.board_url,
            )
        return run_known_review(
            history, registry_path=DEFAULT_REGISTRY, brief=load_search_brief(BRIEF),
            now=datetime.now(UTC), run=args.run_id, enabled=enabled,
            request_budget=budget, include_manual=args.include_manual_providers,
        )

    if args.history_db is not None:
        report = execute(args.history_db)
    else:
        with TemporaryDirectory(prefix="jobsift-known-review-") as instead:
            report = execute(Path(instead) / "review.sqlite")
    print(json.dumps(report, sort_keys=True))


if __name__ == "__main__":
    main()
