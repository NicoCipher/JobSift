"""Run the existing ranked board path without new-company or job-first dependencies."""

from urllib.parse import urlsplit

from job_scout.production_registry import ProductionTarget, load_production_registry
from validation.no_neon_discovery.europe import EUROPE_BOARD_URLS
from validation.no_neon_discovery.optional import CONTROL_BOARDS
from validation.no_neon_discovery.source_cycle import run_source_cycle
from validation.no_neon_discovery.source_routes import CAP, CORE, OPTIONAL, existing_readers


def known_catalog(registry_path):
    """Reuse the pinned registry and explicit review controls, never admit new boards."""
    catalog = {}
    held = set()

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
        if route.source in CORE:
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
    for source in sorted(OPTIONAL):
        target = CONTROL_BOARDS[source]
        append(source, target, f"{source}:{target.board_id}")
    for source, url in EUROPE_BOARD_URLS.items():
        append(source, url, f"{source}:{urlsplit(url).hostname}")
    return catalog, tuple(sorted(held))


def run_known_review(
    history, *, registry_path, brief, now, run, enabled, request_budget, make_readers=existing_readers,
):
    """Read one due board per enabled provider, using known routes and no discovery."""
    if (
        not enabled or not set(enabled) <= set(CAP)
        or type(request_budget) is not int or not 1 <= request_budget <= sum(CAP.values())
    ):
        raise ValueError("invalid known-board review scope")
    catalog, held = known_catalog(registry_path)
    active = {identity: pair for identity, pair in catalog.items() if pair[0] in enabled}
    readers, costs = make_readers(active, brief, now)
    if set(readers) != set(enabled) or any(costs.get(source) != CAP[source] for source in enabled):
        raise ValueError("enabled provider has no reviewed route or known budget")
    history.stage_boards(((source, identity) for identity, (source, _) in active.items()), first_due=now)
    result = run_source_cycle(
        history, run=run, now=now, discover=None, readers=readers, per_board_request_cost=costs,
        sources={identity: source for identity, (source, _) in catalog.items()},
        provider_caps=dict.fromkeys(enabled, 1), total_requests=request_budget, discovery_requests=0,
    )
    return result | {
        "mode": "isolated_known_board_review", "configured_providers": sorted(enabled),
        "held_ambiguous_board_count": sum(key.split(":", 1)[0] in enabled for key in held),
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
    parser.add_argument("--request-budget", type=int, default=sum(CAP.values()))
    args = parser.parse_args()
    if not 1 <= args.request_budget <= sum(CAP.values()):
        parser.error("request budget outside known-board review bounds")
    with TemporaryDirectory(prefix="jobsift-known-review-") as instead:
        report = run_known_review(
            BoardHistory(Path(instead) / "review.sqlite"), registry_path=DEFAULT_REGISTRY,
            brief=load_search_brief(BRIEF), now=datetime.now(UTC), run="manual-known-board-review",
            enabled=set(CAP), request_budget=args.request_budget,
        )
    print(json.dumps(report, sort_keys=True))


if __name__ == "__main__":
    main()
