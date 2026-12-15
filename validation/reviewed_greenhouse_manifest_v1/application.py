"""Offline single-posting review evidence. Never discovers, fetches or approves jobs."""

from __future__ import annotations

import argparse
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from urllib.parse import parse_qs, urlencode

from validation.reviewed_greenhouse_manifest_v1.manifest import (
    _HOSTED_GLOBAL,
    _MAX_BYTES,
    _capture,
    _direct_owner_link,
    _fields,
    _https,
    _json,
    _sha,
    _utc,
)

_BOARD = re.compile(r"[A-Za-z0-9_-]{1,100}")
_EMBED = "/embed/job_app"


@dataclass(frozen=True)
class ReviewedApplicationRoute:
    board: str
    job_id: int
    application_url: str
    evidence_sha256: str
    valid_until: datetime


def _route(value: object, label: str):
    if (
        type(value) is not str or not 0 < len(value) <= 2048 or not value.isascii()
        or any(ord(c) <= 32 or ord(c) == 127 or c in "\\#" for c in value)
    ):
        raise ValueError(f"invalid {label} URL")
    base, divider, query = value.partition("?")
    if not divider:
        raise ValueError(f"invalid {label} URL")
    url = _https(base, label)
    try:
        fields = parse_qs(query, keep_blank_values=True, strict_parsing=True, max_num_fields=3)
    except ValueError as error:
        raise ValueError(f"invalid {label} query") from error
    if any(len(values) != 1 for values in fields.values()):
        raise ValueError(f"ambiguous {label} query")
    return url, {key: values[0] for key, values in fields.items()}


def _application(value: object, *, board: str, job_id: int):
    url, query = _route(value, "application")
    if (
        url.netloc not in _HOSTED_GLOBAL or url.path != _EMBED
        or query.keys() - {"for", "token", "b"}
        or query.get("for") != board or query.get("token") != str(job_id)
    ):
        raise ValueError("application does not identify the exact allowed board and posting")
    return url


def validate_reviewed_application(
    raw: bytes,
    *,
    approved_evidence_sha256: str | None,
    captures: Mapping[str, bytes],
    now: datetime,
) -> ReviewedApplicationRoute:
    """Translate one independently confirmed employer posting into a review-only route.

    Capture metadata (including the authorized employer and final observed application response)
    must be provided by the independent review, not by the URL submitter. The employer capture
    can be rendered HTML from that review. The pin checks integrity, not who issued the capture.
    A successful route does not establish a valid form, original publication, or remote eligibility.
    """
    if (
        not _sha(approved_evidence_sha256) or type(raw) is not bytes
        or not 0 < len(raw) <= _MAX_BYTES or sha256(raw).hexdigest() != approved_evidence_sha256
    ):
        raise ValueError("independent approval of the exact application evidence is required")
    evidence = _fields(
        _json(raw), "schema reviewed_at employer_host board job_id owner_page observed_iframe application",
        "application evidence",
    )
    if evidence["schema"] != "reviewed-greenhouse-application-v1":
        raise ValueError("unexpected application evidence schema")
    reviewed_at = _utc(evidence["reviewed_at"], "application review")
    instant = _utc(now, "application validation")
    board, job_id = evidence["board"], evidence["job_id"]
    if (
        type(board) is not str or not _BOARD.fullmatch(board)
        or type(job_id) is not int or not 0 < job_id <= 999999999999
    ):
        raise ValueError("invalid approved board or posting ID")

    owner_url, html, owner_expiry = _capture(
        evidence["owner_page"], "owner page", "text/html", captures,
        reviewed_at=reviewed_at, now=instant,
    )
    owner, query = _route(owner_url, "owner page")
    if (
        owner.netloc != evidence["employer_host"] or not owner.path.strip("/")
        or owner.netloc == "greenhouse.io" or owner.netloc.endswith(".greenhouse.io")
        or query != {"gh_jid": str(job_id)}
    ):
        raise ValueError("owner page is not the approved employer and exact posting")
    observed = evidence["observed_iframe"]
    _application(observed, board=board, job_id=job_id)
    _direct_owner_link(html, observed, tag="iframe", attribute="src")

    final_url, _, application_expiry = _capture(
        evidence["application"], "application", "text/html", captures,
        reviewed_at=reviewed_at, now=instant,
    )
    final = _application(final_url, board=board, job_id=job_id)
    # The external back-link parameter is not part of the observed ATS board/posting identity.
    query = urlencode({"for": board, "token": str(job_id)})
    assert approved_evidence_sha256 is not None
    canonical = f"https://{final.netloc}{_EMBED}?{query}"
    if final_url != canonical:
        raise ValueError("application capture must be for the exact clean returned URL")
    return ReviewedApplicationRoute(
        board, job_id, canonical, approved_evidence_sha256,
        min(owner_expiry, application_expiry),
    )


def _read_private_file(path: Path) -> bytes:
    """Read only an explicitly selected, bounded private local file."""
    if not path.is_file():
        raise ValueError("the selected evidence input is not a local regular file")
    with path.open("rb") as stream:
        data = stream.read(_MAX_BYTES + 1)
    if not 0 < len(data) <= _MAX_BYTES:
        raise ValueError("the selected evidence input is empty or oversized")
    return data


def _review_key(value: str) -> str:
    source, sep, posting = value.rpartition(":")
    if (
        not sep or not source.startswith("greenhouse:")
        or not _BOARD.fullmatch(source.removeprefix("greenhouse:"))
        or not re.fullmatch(r"[1-9][0-9]{0,11}", posting)
    ):
        raise argparse.ArgumentTypeError("expected greenhouse:BOARD:POSTING_ID")
    return value


def main(argv: Sequence[str] | None = None) -> int:
    """Normalize exactly one authorized route for review; print no job eligibility decision."""
    parser = argparse.ArgumentParser(description=main.__doc__)
    parser.add_argument("--review-only", action="store_true", required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--approved-sha256", required=True, help="Pin from independent reviewer")
    parser.add_argument("--owner-capture", type=Path, required=True)
    parser.add_argument("--application-capture", type=Path, required=True)
    parser.add_argument(
        "--known-review-key", action="append", type=_review_key,
        help="Previously reviewed exact key; repeat to suppress known matches",
    )
    args = parser.parse_args(argv)
    if args.known_review_key is not None and len(args.known_review_key) > 100:
        parser.error("at most 100 known review keys are accepted")
    try:
        manifest = _read_private_file(args.manifest)
        originals = [_read_private_file(path) for path in (args.owner_capture, args.application_capture)]
        route = validate_reviewed_application(
            manifest, approved_evidence_sha256=args.approved_sha256,
            captures={sha256(raw).hexdigest(): raw for raw in originals}, now=datetime.now(UTC),
        )
    except OSError:
        parser.exit(2, "Review held: could not read private evidence inputs\n")
    except ValueError as error:
        parser.exit(2, f"Review held: {error}\n")
    key = f"greenhouse:{route.board}:{route.job_id}"
    if key in (args.known_review_key or ()):
        print(json.dumps({"status": "duplicate_known_review", "review_key": key}, sort_keys=True))
        return 0
    print(json.dumps({
        "status": "review_candidate",
        "source": "greenhouse",
        "source_board_id": route.board,
        "source_job_id": str(route.job_id),
        "apply_url": route.application_url,
        "review_key": key,
        "evidence_sha256": route.evidence_sha256,
        "evidence_valid_until": route.valid_until.isoformat(),
        "duplicate_check": "supplied_keys_only" if args.known_review_key else "not_checked",
    }, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
