"""Offline triage for explicit hosted board-root seeds; no admission or requests."""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Iterable
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlsplit

Source = Literal["greenhouse", "lever", "ashby", "smartrecruiters"]
Instance = Literal["global", "eu"]
RegistryStatus = Literal["unlisted", "static", "admitted", "static_and_admitted"]
Disposition = Literal[
    "unverified_probe_only",
    "already_listed",
    "hold_casing_conflict",
    "hold_greenhouse_instance_conflict",
    "hold_greenhouse_eu",
]
Rejection = Literal["invalid_url", "unsupported_host", "not_board_root"]

_HOSTS: dict[str, tuple[Source, Instance]] = {
    "jobs.ashbyhq.com": ("ashby", "global"),
    "jobs.smartrecruiters.com": ("smartrecruiters", "global"),
    "boards.greenhouse.io": ("greenhouse", "global"),
    "job-boards.greenhouse.io": ("greenhouse", "global"),
    "boards.eu.greenhouse.io": ("greenhouse", "eu"),
    "job-boards.eu.greenhouse.io": ("greenhouse", "eu"),
    "jobs.lever.co": ("lever", "global"),
    "jobs.eu.lever.co": ("lever", "eu"),
}
_CANONICAL_HOSTS: dict[tuple[Source, Instance], str] = {
    ("ashby", "global"): "jobs.ashbyhq.com",
    ("smartrecruiters", "global"): "jobs.smartrecruiters.com",
    ("greenhouse", "global"): "job-boards.greenhouse.io",
    ("greenhouse", "eu"): "job-boards.eu.greenhouse.io",
    ("lever", "global"): "jobs.lever.co",
    ("lever", "eu"): "jobs.eu.lever.co",
}
_PATH = re.compile(r"/([A-Za-z0-9][A-Za-z0-9._-]{0,199})/?")


@dataclass(frozen=True, order=True)
class BoardRoot:
    """An observed location, not a verified employer or production target."""

    source: Source
    instance: Instance
    token: str

    @property
    def registry_identity(self) -> str:
        # Greenhouse production IDs omit the region. Do not treat identity
        # equality as proof that a European route is the global board.
        if self.source == "greenhouse":
            return f"greenhouse:{self.token}"
        if self.source in {"ashby", "smartrecruiters"}:
            return f"{self.source}:{self.token}"
        return f"lever:{self.instance}:{self.token}"

    @property
    def canonical_url(self) -> str:
        return f"https://{_CANONICAL_HOSTS[(self.source, self.instance)]}/{self.token}"


@dataclass(frozen=True)
class BoardSeed:
    root: BoardRoot
    occurrences: int
    registry_status: RegistryStatus
    disposition: Disposition


@dataclass(frozen=True)
class BoardIntake:
    seeds: tuple[BoardSeed, ...]
    rejected: dict[Rejection, int]


def _parse_url(url: str, *, extended: bool) -> tuple[BoardRoot, None] | tuple[None, Rejection]:
    # urlsplit is permissive about whitespace, controls and credentials; this
    # is intentionally a narrower HTTPS, exact-authority-only intake.
    if (
        not isinstance(url, str)
        or not 1 <= len(url) <= 2048
        or not url.isascii()
        or any(ord(c) <= 32 or ord(c) == 127 for c in url)
        or any(c in url for c in ("\\", "?", "#"))
    ):
        return None, "invalid_url"
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None, "invalid_url"
    if parsed.scheme != "https" or not parsed.netloc or "@" in parsed.netloc:
        return None, "invalid_url"
    provider = _HOSTS.get(parsed.netloc.lower())
    if provider is None or (not extended and provider[0] in {"ashby", "smartrecruiters"}):
        return None, "unsupported_host"
    path = _PATH.fullmatch(parsed.path)
    if path is None:
        return None, "not_board_root"
    token = path[1]
    if provider[0] == "smartrecruiters":
        if "." in token:
            return None, "not_board_root"
        token = token.casefold()
    return BoardRoot(*provider, token), None


def _membership(
    identity: str, static: AbstractSet[str], admitted: AbstractSet[str],
) -> RegistryStatus:
    if identity in static:
        return "static_and_admitted" if identity in admitted else "static"
    return "admitted" if identity in admitted else "unlisted"


def intake_board_roots(
    urls: Iterable[str],
    *,
    static_identities: AbstractSet[str],
    admitted_identities: AbstractSet[str],
    extended: bool = False,
) -> BoardIntake:
    """Deduplicate explicit board roots and compare supplied canonical ID sets.

    Input is read only. Nothing here establishes ownership, feed health,
    posting-date evidence, or permission to collect/publish. Unknown compatible
    rows are merely probe candidates for a separate, authorized verification.
    """
    roots: Counter[BoardRoot] = Counter()
    rejected: Counter[Rejection] = Counter()
    for url in urls:
        root, rejection = _parse_url(url, extended=extended)
        if root is None:
            rejected[rejection] += 1
        else:
            roots[root] += 1

    exact_spellings: dict[str, set[str]] = defaultdict(set)
    for identity in static_identities | admitted_identities:
        exact_spellings[identity.casefold()].add(identity)
    greenhouse_instances: dict[str, set[Instance]] = defaultdict(set)
    for root in roots:
        identity = root.registry_identity
        exact_spellings[identity.casefold()].add(identity)
        if root.source == "greenhouse":
            greenhouse_instances[identity.casefold()].add(root.instance)

    seeds: list[BoardSeed] = []
    for root in sorted(roots):
        identity = root.registry_identity
        folded = identity.casefold()
        registry_status = _membership(identity, static_identities, admitted_identities)
        disposition: Disposition
        if root.source == "greenhouse" and len(greenhouse_instances[folded]) > 1:
            disposition = "hold_greenhouse_instance_conflict"
        elif root.source == "greenhouse" and root.instance == "eu":
            disposition = "hold_greenhouse_eu"
        elif len(exact_spellings[folded]) > 1:
            disposition = "hold_casing_conflict"
        elif registry_status != "unlisted":
            disposition = "already_listed"
        else:
            disposition = "unverified_probe_only"
        seeds.append(BoardSeed(root, roots[root], registry_status, disposition))

    return BoardIntake(tuple(seeds), dict(sorted(rejected.items())))


def discover_board_roots(
    urls: Iterable[str],
    *,
    static_identities: AbstractSet[str],
    admitted_identities: AbstractSet[str],
) -> BoardIntake:
    """Combine explicit roots and observed hosted postings for offline review.

    Only promote a posting to a seed when the historical parser independently
    derives exactly the identity of its literal first path segment.
    """
    from job_scout.target_universe import HistoricalLink, derive_link

    def as_root(url: str) -> str:
        _, reason = _parse_url(url, extended=True)
        if reason != "not_board_root":
            return url
        parsed = urlsplit(url)
        segment = parsed.path.removeprefix("/").partition("/")[0]
        candidate = f"https://{parsed.netloc}/{segment}"
        root, _ = _parse_url(candidate, extended=True)
        if root is None:
            return url
        try:
            parsed_job = derive_link(HistoricalLink(sheet="offline", row=1, order=0, url=url))
        except ValueError:
            return url
        return candidate if parsed_job.identity == root.registry_identity else url

    return intake_board_roots(
        (as_root(url) for url in urls),
        static_identities=static_identities,
        admitted_identities=admitted_identities,
        extended=True,
    )
