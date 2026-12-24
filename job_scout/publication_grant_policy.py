"""Explicit, pinned operator-local policy for a single scoped preparation attempt."""

import json
import re
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from uuid import UUID

from job_scout.live_runner import LiveRunnerConfig
from job_scout.teamtailor_discovery_preparation import PublicationPreparationGrant

_FIELDS = {
    "version", "grant_id", "client_id", "profile_id", "destination_id", "brief_sha256",
    "destination_sha256", "provider_boards", "expires_at", "max_requests",
}


_BOARD_MODE = "board_discovery_enabled"
_DELIVERY_MODE = "delivery_mode"
_OPTIONAL = {_BOARD_MODE, _DELIVERY_MODE}


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate publication policy field")
        result[key] = value
    return result


def load_publication_grant(
    path: Path, digest: str, *, database: Path, output: Path, client_id: str,
    profile_id: str, now: datetime,
) -> PublicationPreparationGrant:
    with path.open("rb") as stream:
        raw = stream.read(8193)
    if not re.fullmatch(r"[0-9a-f]{64}", digest) or len(raw) > 8192 or sha256(raw).hexdigest() != digest:
        raise ValueError("publication policy does not match its pinned digest")
    policy = json.loads(raw, object_pairs_hook=_unique)
    if (
        not isinstance(policy, dict) or set(policy) - _OPTIONAL != _FIELDS
        or type(policy.get(_BOARD_MODE, False)) is not bool
        or policy.get(_DELIVERY_MODE, "review") not in ("review", "auto")
        or policy["version"] != "publication-preparation-v1"
        or any(not isinstance(policy[name], str) or not policy[name]
               for name in _FIELDS - {"provider_boards", "max_requests"})
        or policy["client_id"] != client_id or policy["profile_id"] != profile_id
        or not all(re.fullmatch(r"[0-9a-f]{64}", policy[name])
                   for name in ("brief_sha256", "destination_sha256"))
        or type(policy["max_requests"]) is not int or not 2 <= policy["max_requests"] <= 15
    ):
        raise ValueError("invalid publication policy")
    identity = UUID(policy["grant_id"])
    expires = datetime.fromisoformat(policy["expires_at"])
    if (
        str(identity) != policy["grant_id"] or identity.version != 4
        or expires.utcoffset() is None or not now < expires <= now + timedelta(hours=6)
    ):
        raise ValueError("invalid publication reservation or expiry")
    scopes = policy["provider_boards"]
    if (
        not isinstance(scopes, list) or not 1 <= len(scopes) <= 8
        or any(not isinstance(pair, list) or len(pair) != 2
               or not isinstance(pair[0], str) or not isinstance(pair[1], list)
               or not 1 <= len(pair[1]) <= 3
               or not all(isinstance(board, str) and board for board in pair[1])
               or len(set(pair[1])) != len(pair[1]) for pair in scopes)
        or len({pair[0] for pair in scopes}) != len(scopes)
    ):
        raise ValueError("invalid publication board scopes")
    # No path or credential from the grant may override the existing private
    # registered profile. The exact managed brief replaces the unused plan path.
    config = LiveRunnerConfig(
        plan_path=output.parent / "unused-publication-plan",
        database_path=database, csv_path=output.parent / "unused-publication-csv",
        reports_dir=output.parent, spreadsheet_id=None, sheet_tab=None,
        quota=policy["max_requests"], interval_seconds=3600, timezone="UTC",
        auto_release=False, allow_partial=False, run_once=True,
        destination_id=policy["destination_id"], profile_managed=True,
        source_before_delivery=False, max_profile_batch_size=policy["max_requests"],
        prepare_for_auto_profile=policy.get(_DELIVERY_MODE, "review") == "auto",
    )
    return PublicationPreparationGrant(
        config, client_id, profile_id, policy["brief_sha256"], policy["destination_sha256"],
        tuple((provider, frozenset(boards)) for provider, boards in scopes),
        expires, policy["max_requests"], str(identity), digest, policy.get(_BOARD_MODE, False),
    )


def scheduled_slot_policy(raw: bytes, *, now: datetime) -> bytes:
    """Derive one immutable grant for a previously authorized discovery slot.

    A pinned recurring scope never authorizes additional slots or requests.
    Changing its contents cannot reset the existing slot reservation.
    """
    policy = json.loads(raw, object_pairs_hook=_unique)
    expected = (_FIELDS - {"grant_id", "expires_at"}) | {"valid_from", "valid_until"}
    if (
        not isinstance(policy, dict) or set(policy) - _OPTIONAL != expected
        or type(policy.get(_BOARD_MODE, False)) is not bool
        or policy.get(_DELIVERY_MODE, "review") not in ("review", "auto")
        or policy["version"] != "publication-preparation-recurring-v1"
        or now.utcoffset() is None
        or not all(isinstance(policy[name], str) for name in ("valid_from", "valid_until"))
    ):
        raise ValueError("invalid recurring publication policy")
    begin = datetime.fromisoformat(policy["valid_from"])
    end = datetime.fromisoformat(policy["valid_until"])
    if (
        begin.utcoffset() is None or end.utcoffset() is None
        or not begin <= now < end or end - begin > timedelta(days=31)
    ):
        raise ValueError("recurring publication authority unavailable")
    current = now.astimezone(UTC)
    # These are the *existing* 00:43, 08:43, 16:43 UTC slots. A delayed
    # invocation may use at most the first two hours of its current slot.
    slot = current.replace(hour=(current.hour // 8) * 8, minute=43, second=0, microsecond=0)
    if not begin <= slot <= current < slot + timedelta(hours=2):
        raise ValueError("outside authorized publication slot")
    expiry = min(end, slot + timedelta(hours=2))
    # Global per-repository slot identity: switching client, board list, or
    # policy hash cannot buy another grant in that slot. UUID format matches
    # the existing durable claim contract; no second storage or scheduler.
    identity = UUID(bytes=sha256(f"jobsift-scheduled-publication-v1:{slot.isoformat()}".encode()).digest()[:16],
                    version=4)
    one_use = {key: value for key, value in policy.items() if key not in {"valid_from", "valid_until"}}
    one_use.update(version="publication-preparation-v1", grant_id=str(identity), expires_at=expiry.isoformat())
    return json.dumps(one_use, sort_keys=True, separators=(",", ":")).encode()
