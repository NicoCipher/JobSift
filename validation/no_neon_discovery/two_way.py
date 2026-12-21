"""Run board-first collection beside bounded job-first search, then verify unique leads."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from job_scout.domain.models import Job
from job_scout.history import source_identity
from job_scout.posting_freshness import OriginalPublicationProof
from validation.no_neon_discovery.employer_intake import _public_https
from validation.no_neon_discovery.provider_routing import parse_review_board_url
from validation.no_neon_discovery.review_links import canonical_lead_key
from validation.no_neon_discovery.source_cycle import run_source_cycle
from validation.no_neon_discovery.source_evidence import verified_board_yield

DIRECT_SOURCES = frozenset({"greenhouse", "ashby", "lever", "smartrecruiters"})


def _posting_key(url):
    try:
        _public_https(url)
        source, board, posting = source_identity(url)
    except ValueError:
        return None
    if source not in DIRECT_SOURCES or not board or not posting:
        return None
    return source, board.casefold(), posting


def _lead_board(url):
    parsed = parse_review_board_url(url)
    if parsed is None or parsed.kind != "posting":
        return None
    return parsed.source, parsed.identity, canonical_lead_key(parsed.source, url)


@dataclass(frozen=True)
class BoardWave:
    requests: int
    verified_urls: tuple[str, ...] = ()
    verified_keys: tuple[tuple[str, str, str], ...] = ()


@dataclass(frozen=True)
class SearchedLeads:
    requests: int
    urls: tuple[str, ...] = ()


@dataclass(frozen=True)
class VerifiedLead:
    requests: int
    job: Job | None = None
    proof: OriginalPublicationProof | None = None
    accepting: bool = False


def _require_count(count, ceiling):
    if type(count) is not int or not 0 <= count <= ceiling:
        raise ValueError("source exceeds the reserved request budget")
    return count


def _read_optional(future, cap):
    try:
        return future.result(), False
    except TimeoutError:
        return SearchedLeads(cap), True


def source_two_ways(
    *, board_run, job_search, verify, brief, now, total_requests,
    board_requests, search_requests, verification_requests, known_boards=(),
):
    """Start board-first and job search together; verify deduped jobs afterward.

    Both request senders must enforce their own cap and deadline. A timeout on
    job discovery does not cancel known-board progress. This never publishes.
    """
    if (
        now.utcoffset() is None
        or any(type(n) is not int for n in (total_requests, board_requests, search_requests,
                                            verification_requests))
        or not 1 <= total_requests <= 1_200
        or not 1 <= search_requests <= 5 or not 0 <= verification_requests <= 10
        or board_requests <= search_requests + verification_requests
        or board_requests + search_requests + verification_requests > total_requests
    ):
        raise ValueError("invalid two-way source allocation")
    with ThreadPoolExecutor(max_workers=2) as pool:
        board_future = pool.submit(board_run, board_requests)
        search_future = pool.submit(job_search, search_requests)
        board = board_future.result()
        searched, search_timeout = _read_optional(search_future, search_requests)
    if not isinstance(board, BoardWave) or not isinstance(searched, SearchedLeads):
        raise TypeError("unexpected source evidence")
    used = _require_count(board.requests, board_requests) + _require_count(searched.requests, search_requests)
    if len(searched.urls) > 30:
        raise ValueError("job-search lead limit exceeded")
    seen = {ref for url in board.verified_urls if (ref := _posting_key(url)) is not None}
    seen.update(board.verified_keys)
    board_verified = len(seen)
    known = {identity.casefold() for identity in known_boards}
    known.update(f"{source}:{board}" for source, board, _ in seen)
    new_board_leads = {}
    verification_used = 0
    verification_attempts = 0
    added = []
    for url in searched.urls:
        key = _posting_key(url)
        if key is None:
            lead = _lead_board(url)
            if lead is not None and lead[1] not in known:
                new_board_leads.setdefault(lead[1], url)
            continue
        if key in seen:
            continue
        identity = f"{key[0]}:{key[1]}"
        if identity not in known:
            # The supplied URL is a lead only. Employer affiliation and board
            # health still need their own evidence before the board can be used.
            new_board_leads.setdefault(identity, url)
        if verification_attempts == verification_requests:
            continue
        seen.add(key)
        verification_attempts += 1
        try:
            item = verify(url, 1)
        except TimeoutError:
            verification_used += 1
            continue
        if not isinstance(item, VerifiedLead):
            raise TypeError("unexpected verification evidence")
        verification_used += _require_count(item.requests, 1)
        if (
            item.requests != 1 or item.job is None or item.proof is None
            or not item.accepting or _posting_key(str(item.job.canonical_url)) != key
        ):
            continue
        evidence = verified_board_yield(
            f"{key[0]}:{key[1]}", (item.job,), brief, now=now,
            proofs={item.job.id: item.proof}, accepting_jobs={item.job.id},
        )
        if evidence:
            added.append(str(item.job.canonical_url))
    return {
        "board_verified": board_verified, "job_first_additional": tuple(added),
        "job_search_status": "timed_out" if search_timeout else "completed",
        "new_board_leads_only": tuple(sorted(new_board_leads.items())),
        "requests": used + verification_used, "verification_attempts": verification_attempts,
        "links_published": 0,
    }


def ranked_two_way(
    history, *, run, now, sources, readers, per_board_request_cost, provider_caps,
    job_search, verify, brief, total_requests, board_requests, search_requests, verification_requests,
):
    """Reuse the ranked board flow, with no synchronous board discovery on its path."""
    def board_lane(cap):
        keys = []

        def remember(board_identity, posting):
            source, board = board_identity.split(":", 1)
            keys.append((source, board, posting))

        report = run_source_cycle(
            history, run=run, now=now, discover=None, sources=sources, readers=readers,
            per_board_request_cost=per_board_request_cost, provider_caps=provider_caps,
            total_requests=cap, discovery_requests=0, on_verified=remember,
        )
        return BoardWave(report["requests"], verified_keys=tuple(keys))

    return source_two_ways(
        board_run=board_lane, job_search=job_search, verify=verify, brief=brief, now=now,
        total_requests=total_requests, board_requests=board_requests,
        search_requests=search_requests, verification_requests=verification_requests,
        known_boards=sources,
    )
