"""Bounded, explicit preview-only use of the existing profile delivery runner."""

from __future__ import annotations

import json
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

from job_scout.deferred_review_store import DeferredReviewStore
from job_scout.delivery_destinations import logical_destination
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
from job_scout.storage.daily_batches import DailyBatchStore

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
    static = isinstance(policy, dict) and policy.get("version") == "review-preview-v2"
    expected_fields = _POLICY_FIELDS | ({"static_file_sha256"} if static else set())
    if (
        not isinstance(policy, dict) or set(policy) != expected_fields
        or policy["version"] not in {"review-preview-v1", "review-preview-v2"}
        or any(not isinstance(policy[name], str) or not policy[name]
               for name in expected_fields - {"allowlist"})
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
        static_file_sha256=policy.get("static_file_sha256"),
    )


def run_review_preview(*, repository, authorization, key, gateway_factory):
    """At most one receipt per invocation; unresolved append recovery comes first."""
    from job_scout.strict_release_guard import active_binding, static_automatic_target_matches

    binding = active_binding()
    if authorization.static_file_sha256 is not None:
        if (not static_automatic_target_matches(binding)
                or binding.digest != authorization.static_file_sha256
                or (binding.client_id, binding.destination_id) !=
                (authorization.client_id, authorization.verified_destination_id)):
            raise ValueError("static Review preview scope held")
    elif binding is not None:
        raise ValueError("managed Review preview cannot use a static scope")
    private = DeferredReviewStore(
        repository,
        profile_id=delivery_profile_control_id(
            authorization.client_id, authorization.verified_destination_id,
        ),
        key=key, static_binding=binding,
    )
    gate = _PreviewGate(repository, private, authorization)
    # First look for an exact prior journal; a paused profile may only
    # reconcile, never prepare or authorize another append.
    with repository.connect() as c:
        _schema(c)
        pending = c.execute(
            "SELECT batch_id,generation_id FROM daily_batches WHERE client_id=? AND destination=? "
            "AND status!='delivered' AND purpose='needs_review' AND export_after_sha256 IS NOT NULL "
            "LIMIT 2", (authorization.client_id, logical_destination(authorization.preview_destination_id)),
        ).fetchall()
        if len(pending) > 1:
            raise RetryableDestinationConflict("ambiguous pending Review preview")
        if pending:
            # A journal is never bypassed by policy drift or another candidate.
            # Prove the exact immutable owning receipt before opening a gateway.
            prior = DailyBatchStore._load(c, pending[0]["batch_id"], preview=True)
            DailyBatchStore._require_generation(prior, pending[0]["generation_id"])
            _PreviewGate(repository, private, authorization, reconcile_only=True).authenticate_recovery(c, prior)
    if pending:
        result = finalize_review_preview(
            repository=repository, private=private, authorization=authorization,
            batch_id=pending[0]["batch_id"], expected_generation_id=pending[0]["generation_id"],
            sheets_gateway=gateway_factory(), reconcile_only=True,
        )
        return {"action": "review_preview_reconciled" if result.status == "delivered"
                else "review_preview_held"}

    # Ordinary preview preparation requires the original active scope and
    # protected key; no reconciliation exception reaches this branch.
    private.load_registered_brief(authorization.client_id)
    with repository.connect() as c:
        _parent, preview = gate._bound_destinations(c)
    held_unpublished = Counter()
    for evidence in private.read(as_of=datetime.now(UTC)):
        if not authorization.permits(evidence):
            continue
        candidate_key = review_key(
            evidence.provider, evidence.board, str(evidence.provider_posting_id),
        )
        with repository.connect() as c:
            existing = c.execute(
                "SELECT batch_id,status,client_id,destination,delivered_at,"
                "export_before_sha256,export_after_sha256 FROM daily_batches WHERE preview_key=?",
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
            if (
                existing and existing["status"] in {"prepared", "failed"}
                and existing["delivered_at"] is None
                and existing["export_before_sha256"] is None
                and existing["export_after_sha256"] is None
            ):
                # An exact frozen receipt without any append journal is not
                # authority to send changed public evidence or approval. Keep
                # it immutable; hold only this candidate instead of starving
                # independent currently eligible candidates.
                prior = DailyBatchStore._load(c, existing["batch_id"], preview=True)
                r = prior.request
                if (
                    r.client_id == authorization.client_id
                    and r.destination == preview.logical_uri
                    and r.destination_id == authorization.preview_destination_id
                    and r.destination_config_sha256 == authorization.preview_config_sha256
                    and r.verified_destination_id == authorization.verified_destination_id
                    and r.verified_config_sha256 == authorization.verified_config_sha256
                    and r.preview_key == candidate_key
                    and (r.policy_sha256 != authorization.fingerprint or r.row != gate._row(evidence))
                ):
                    changed_policy = r.policy_sha256 != authorization.fingerprint
                    changed_row = r.row != gate._row(evidence)
                    reason = ("policy_and_public_row_changed" if changed_policy and changed_row
                              else "policy_changed" if changed_policy else "public_row_changed")
                    held_unpublished[reason] += 1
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
        return {
            "action": "review_preview_delivered" if result.status == "delivered" else "review_preview_held",
            **({"held_unpublished": sum(held_unpublished.values()),
                "held_unpublished_reasons": dict(sorted(held_unpublished.items()))}
               if held_unpublished else {}),
        }
    if held_unpublished:
        return {
            "action": "review_preview_held",
            "held_unpublished": sum(held_unpublished.values()),
            "held_unpublished_reasons": dict(sorted(held_unpublished.items())),
        }
    return {"action": "review_preview_empty"}
