"""Bounded, explicit preview-only use of the existing profile delivery runner."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from job_scout.deferred_review_store import DeferredReviewStore
from job_scout.delivery_profiles import delivery_profile_control_id
from job_scout.domain.daily_batch import RetryableDestinationConflict
from job_scout.domain.review_preview import review_key
from job_scout.review_preview import (
    ReviewPreviewAuthorization,
    _PreviewGate,
    _schema,
    finalize_review_preview,
    prepare_review_preview,
)

_POLICY_FIELDS = {
    "version", "client_id", "verified_destination_id", "verified_config_sha256",
    "preview_destination_id", "preview_config_sha256", "allowlist",
}


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate Review preview policy field")
        result[key] = value
    return result


def load_preview_policy(path: Path) -> ReviewPreviewAuthorization:
    """Read an explicitly supplied exact, non-secret policy; never default one."""
    with path.open("rb") as stream:
        raw = stream.read(8193)
    if len(raw) > 8192:
        raise ValueError("Review preview policy too large")
    policy = json.loads(raw, object_pairs_hook=_unique_object)
    if (
        not isinstance(policy, dict) or set(policy) != _POLICY_FIELDS
        or policy["version"] != "review-preview-v1"
        or any(not isinstance(policy[name], str) or not policy[name]
               for name in _POLICY_FIELDS - {"allowlist"})
        or not isinstance(policy["allowlist"], list)
        or not policy["allowlist"]
        or any(not isinstance(pair, list) or len(pair) != 2
               or not isinstance(pair[0], str) or not isinstance(pair[1], list)
               or not all(isinstance(value, str) for value in pair[1])
               for pair in policy["allowlist"])
    ):
        raise ValueError("invalid Review preview policy")
    return ReviewPreviewAuthorization(
        policy["client_id"], policy["verified_destination_id"],
        policy["verified_config_sha256"], policy["preview_destination_id"],
        policy["preview_config_sha256"],
        tuple((provider, tuple(missing)) for provider, missing in policy["allowlist"]),
    )


def run_review_preview(*, repository, authorization, key, gateway_factory):
    """At most one receipt per invocation; unresolved append recovery comes first."""
    private = DeferredReviewStore(
        repository,
        profile_id=delivery_profile_control_id(
            authorization.client_id, authorization.verified_destination_id,
        ),
        key=key,
    )
    gate = _PreviewGate(repository, private, authorization)
    # Preflight exact durable identities before constructing a Sheet gateway.
    private.load_registered_brief(authorization.client_id)
    with repository.connect() as c:
        _schema(c)
        _parent, preview = gate._bound_destinations(c)
        pending = c.execute(
            "SELECT batch_id,generation_id FROM daily_batches WHERE client_id=? AND destination=? "
            "AND status!='delivered' AND purpose='needs_review' AND export_after_sha256 IS NOT NULL "
            "LIMIT 2", (authorization.client_id, preview.logical_uri),
        ).fetchall()
        if len(pending) > 1:
            raise RetryableDestinationConflict("ambiguous pending Review preview")
    if pending:
        result = finalize_review_preview(
            repository=repository, private=private, authorization=authorization,
            batch_id=pending[0]["batch_id"], expected_generation_id=pending[0]["generation_id"],
            sheets_gateway=gateway_factory(), reconcile_only=True,
        )
        return {"action": "review_preview_reconciled" if result.status == "delivered"
                else "review_preview_held"}

    for evidence in private.read(as_of=datetime.now(UTC)):
        if not authorization.permits(evidence):
            continue
        candidate_key = review_key(
            evidence.provider, evidence.board, str(evidence.provider_posting_id),
        )
        with repository.connect() as c:
            existing = c.execute(
                "SELECT status,client_id,destination FROM daily_batches WHERE preview_key=?",
                (candidate_key,),
            ).fetchone()
            if existing and (existing["status"] == "delivered"
                             or existing["client_id"] != authorization.client_id
                             or existing["destination"] != preview.logical_uri):
                continue
            try:
                gate._reject_known(c, evidence)
            except RetryableDestinationConflict:
                continue
            # The legacy unresolved-journal uniqueness constraint is global by
            # logical destination, even across separately registered clients.
            # Never weaken it or send a peer's reconciliation to our gateway.
            peer_pending = c.execute(
                "SELECT 1 FROM daily_batches WHERE destination=? AND client_id<>? "
                "AND status!='delivered' AND export_after_sha256 IS NOT NULL LIMIT 1",
                (preview.logical_uri, authorization.client_id),
            ).fetchone()
            if peer_pending:
                raise RetryableDestinationConflict("Review destination journal held by peer")
        prepared = prepare_review_preview(
            repository=repository, private=private, authorization=authorization,
            provider=evidence.provider, board=evidence.board,
            posting_id=str(evidence.provider_posting_id),
        )
        result = finalize_review_preview(
            repository=repository, private=private, authorization=authorization,
            batch_id=prepared.batch_id, expected_generation_id=prepared.generation_id,
            sheets_gateway=gateway_factory(),
        )
        return {"action": "review_preview_delivered" if result.status == "delivered"
                else "review_preview_held"}
    return {"action": "review_preview_empty"}
