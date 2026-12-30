"""Dedicated single-use staging claim; does not accept any release scope."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from threading import Lock

from job_scout.headcount_hourly_session import _direct_client
from job_scout.index_journal_genesis import _api, _install_token
from job_scout.managed_candidate_preparation import ManagedCandidateApproval
from job_scout.neon_pilot_tag_claim import PILOT_TAG
from job_scout.neon_provider_backed_pilot import (
    _digest,
    _free_plan_valid,
    _hold,
    _observation_digest,
)
from job_scout.neon_provider_backed_preparation import (
    ConsumedProviderPreparation,
    ProviderPreparationScope,
    _meter_valid,
)
from job_scout.storage.shared_index_github_fixture import APP_ID, OWNER_ID
from job_scout.storage.shared_index_journal import (
    INITIAL_README_HEAD,
    REPOSITORY_ID,
    REPOSITORY_NAME,
)

STAGE_TAG = "refs/tags/jobsift-neon-stage-dec27"
RESUME_TAG = "refs/tags/jobsift-neon-resume-dec28"
AUTOMATIC_ACTIVATION_TAG = "refs/tags/jobsift-neon-automatic-activation-v1"
_REPO = "/repos/" + REPOSITORY_NAME
_SUFFIX = STAGE_TAG.removeprefix("refs/")
_ROOT = INITIAL_README_HEAD


@dataclass(frozen=True, repr=False)
class PreparationMarkerPin:
    creation_rule_id: int
    creation_updated_at: str
    immutable_rule_id: int
    immutable_updated_at: str
    owner_verified_exact_bypass: bool
    captured_at: str
    creation_review_sha256: str
    immutable_review_sha256: str


def _time(value):
    if type(value) is not str:
        _hold()
    result = datetime.fromisoformat(value)
    if result.tzinfo is not UTC:
        _hold()
    return result


def _marker(result, *, tag=STAGE_TAG):
    if (
        type(result) is not dict
        or tag not in {STAGE_TAG, RESUME_TAG, AUTOMATIC_ACTIVATION_TAG}
        or result.get("ref") != tag
        or type(result.get("object")) is not dict
        or result["object"].get("type") != "commit"
        or result["object"].get("sha") != _ROOT
    ):
        _hold()


def _reviewed_rule(rule_id, updated, create, *, tag=STAGE_TAG):
    return _digest(
        {
            "id": rule_id,
            "source_type": "Repository",
            "source": REPOSITORY_NAME,
            "target": "tag",
            "enforcement": "active",
            "updated_at": updated,
            "conditions": {"ref_name": {"include": [tag], "exclude": []}},
            "rules": [{"type": t} for t in (["creation"] if create else ["deletion", "update"])],
            "bypass_actors": [
                {"actor_id": int(APP_ID), "actor_type": "Integration", "bypass_mode": "always"}
            ]
            if create
            else [],
        }
    )


def _rule(rule, *, rule_id, updated, create, owner_verified, tag=STAGE_TAG):
    if (
        tag not in {STAGE_TAG, RESUME_TAG, AUTOMATIC_ACTIVATION_TAG}
        or type(rule) is not dict
        or type(rule.get("id")) is not int
        or rule["id"] != rule_id
        or rule.get("source_type") != "Repository"
        or rule.get("source") != REPOSITORY_NAME
        or rule.get("target") != "tag"
        or rule.get("enforcement") != "active"
        or rule.get("updated_at") != updated
        or rule.get("conditions") != {"ref_name": {"include": [tag], "exclude": []}}
    ):
        _hold()
    rules = rule.get("rules")
    types = ["creation"] if create else ["deletion", "update"]
    if (
        type(rules) is not list
        or any(type(entry) is not dict or set(entry) != {"type"} for entry in rules)
        or sorted(entry["type"] for entry in rules) != types
    ):
        _hold()
    bypass = (
        [{"actor_id": int(APP_ID), "actor_type": "Integration", "bypass_mode": "always"}]
        if create
        else []
    )
    # Missing API detail can only be covered by the separately approved
    # exact static owner inspection for these rule IDs and updated times.
    if "bypass_actors" in rule:
        if rule["bypass_actors"] != bypass:
            _hold()
    elif owner_verified is not True:
        _hold()


def _consume_fixed_marker(*, client, env, pin, current, tag):
    """Private mechanical transition; typed caller checks owner, meter and pin."""
    if tag not in {STAGE_TAG, RESUME_TAG, AUTOMATIC_ACTIVATION_TAG} or tag == PILOT_TAG:
        _hold()
    suffix = tag.removeprefix("refs/")
    token = _install_token(client, env, current())
    try:
        current()
        repo = _api(client, token, "GET", _REPO, require_uncached=True)
        if (
            type(repo.get("id")) is not int
            or repo["id"] != int(REPOSITORY_ID)
            or repo.get("full_name") != REPOSITORY_NAME
            or repo.get("private") is not False
            or type(repo.get("owner")) is not dict
            or repo["owner"].get("id") != OWNER_ID
        ):
            _hold()
        current()
        root = _api(client, token, "GET", _REPO + "/git/commits/" + _ROOT, require_uncached=True)
        if root.get("sha") != _ROOT or root.get("parents") != []:
            _hold()

        def verify_rules():
            for rule_id, updated, create in (
                (pin.creation_rule_id, pin.creation_updated_at, True),
                (pin.immutable_rule_id, pin.immutable_updated_at, False),
            ):
                current()
                rule = _api(
                    client,
                    token,
                    "GET",
                    _REPO + "/rulesets/" + str(rule_id),
                    require_uncached=True,
                )
                _rule(
                    rule,
                    rule_id=rule_id,
                    updated=updated,
                    create=create,
                    owner_verified=pin.owner_verified_exact_bypass,
                    tag=tag,
                )

        verify_rules()
        current()
        if (
            _api(
                client,
                token,
                "GET",
                _REPO + "/git/matching-refs/" + suffix,
                array=True,
                require_uncached=True,
            )
            != []
        ):
            _hold()
        current()
        _marker(
            _api(
                client,
                token,
                "POST",
                _REPO + "/git/refs",
                expected=201,
                body={"ref": tag, "sha": _ROOT},
            ),
            tag=tag,
        )
        current()
        _marker(
            _api(client, token, "GET", _REPO + "/git/ref/" + suffix, require_uncached=True), tag=tag
        )
        verify_rules()
    finally:
        _api(client, token, "DELETE", "/installation/token", expected=204)
    return current()


class OneUsePreparationTagClaim:
    """Consume only a verified exact preparation scope, never a release tag.

    The actual protected launcher must pin the independently owner-reviewed
    marker rules and stage owner gate before invoking this object.
    """

    def __init__(self, *, client, env, pin, approval, authorize, clock):
        self._client = client
        self._transport = client._transport
        self._env = env
        self._pin = pin
        self._approval = approval
        self._authorize = authorize
        self._clock = clock
        self._lock = Lock()
        self._attempted = False

    def __call__(self, scope, observation, free_plan, observed):
        with self._lock:
            if self._attempted:
                _hold()
            self._attempted = True
        try:
            p = self._pin
            if (
                type(scope) is not ProviderPreparationScope
                or type(p) is not PreparationMarkerPin
                or type(self._approval) is not ManagedCandidateApproval
                or self._approval.action != "prepare_one"
                or STAGE_TAG == PILOT_TAG
                or not callable(self._authorize)
                or _digest(asdict(p)) != scope.marker_pin_sha256
                or _digest(asdict(self._approval)) != scope.approval_sha256
                or self._env.get("JOBSIFT_NEON_PREP_MARKER_PIN_SHA256") != scope.marker_pin_sha256
                or p.owner_verified_exact_bypass is not True
                or p.creation_review_sha256
                != _reviewed_rule(p.creation_rule_id, p.creation_updated_at, True)
                or p.immutable_review_sha256
                != _reviewed_rule(p.immutable_rule_id, p.immutable_updated_at, False)
                or type(p.creation_rule_id) is not int
                or type(p.immutable_rule_id) is not int
                or min(p.creation_rule_id, p.immutable_rule_id) <= 0
                or p.creation_rule_id == p.immutable_rule_id
                or not _time(p.creation_updated_at) <= _time(p.captured_at) <= scope.approved_at
                or not _time(p.immutable_updated_at) <= _time(p.captured_at) <= scope.approved_at
                or not scope.deadline <= _time(p.captured_at) + timedelta(minutes=5)
                or not free_plan.captured_at <= observation.captured_at <= observed
            ):
                _hold()
            latest = observed
            client = self._client

            def current():
                nonlocal latest
                now = self._clock()
                if (
                    not latest <= now < _time(p.captured_at) + timedelta(minutes=5)
                    or not _meter_valid(scope, observation, now)
                    or not _free_plan_valid(scope, free_plan, now)
                    or self._authorize(scope, self._approval) is not True
                    or not _direct_client(client, self._transport)
                ):
                    _hold()
                latest = now
                return now

            at = _consume_fixed_marker(
                client=client, env=self._env, pin=p, current=current, tag=STAGE_TAG
            )
            return ConsumedProviderPreparation(
                scope,
                _observation_digest(observation, free_plan),
                at,
                self._approval.reservation_id,
            )
        except Exception:  # noqa: BLE001 -- redact and do not retry.
            _hold()
