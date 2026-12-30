"""Verify a separate protected staging job before any live admission.

This is not a live launcher or an activation authority. The actual dedicated
main-only environment and immutable workflow must be created and reviewed,
including a static host pin and independently verified administrator bypass
disabled. The stage never borrows the release environment or approval.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta

from job_scout.headcount_hourly_session import _direct_client
from job_scout.index_journal_genesis import _api
from job_scout.managed_candidate_preparation import ManagedCandidateApproval
from job_scout.neon_pilot_owner_gate import _owner, _positive_id, _repo
from job_scout.neon_provider_backed_pilot import _digest, _hold, _utc
from job_scout.neon_provider_backed_preparation import _scope_valid
from job_scout.storage.shared_index_github_fixture import OWNER_ID

_REPO = "NicoCipher/JobSift"
_REPO_ID = 1356268330
_WORKFLOW = ".github/workflows/neon-provider-backed-preparation.yml"
_ENVIRONMENT = "jobsift-neon-provider-preparation-dec28"
_PREFIX = "/repos/" + _REPO
# Do not accept either the source/genesis or existing release environment.
_OTHER_PROTECTED_ENV_IDS = {32291055275, 32329363592}


@dataclass(frozen=True, repr=False)
class PreparationHostPin:
    workflow_id: int
    environment_id: int
    environment_updated_at: str
    # Only a separately owner-approved static host inspection, not an input.
    owner_verified_no_admin_bypass: bool
    owner_verified_no_secret_shadow: bool
    captured_at: str
    reviewed_configuration_sha256: str


def _reviewed_configuration(host):
    return _digest(
        {
            "id": host.environment_id,
            "name": _ENVIRONMENT,
            "updated_at": host.environment_updated_at,
            "reviewer_id": OWNER_ID,
            "allow_admin_bypass": False,
            "prevent_self_review": False,
            "branch": "main",
            "no_secret_shadow": True,
        }
    )


@dataclass(frozen=True, repr=False)
class _PreparationOwnerGate:
    scope: object = field(repr=False)
    approval: ManagedCandidateApproval = field(repr=False)
    verified_at: datetime
    witness_expires_at: datetime
    clock: object = field(repr=False, compare=False)

    def __call__(self, scope, approval):
        try:
            now = self.clock()
            return (
                scope == self.scope
                and type(approval) is ManagedCandidateApproval
                and approval == self.approval
                and approval.action == "prepare_one"
                and _digest(asdict(approval)) == scope.approval_sha256
                and _utc(now)
                and self.verified_at <= now < self.witness_expires_at
                and _scope_valid(scope, now)
            )
        except Exception:  # noqa: BLE001 -- local check fails closed.
            return False


def _verify_same_environment_run(client, env, *, scope, host, clock, workflow, prefix, scope_valid,
                                 witness_window=timedelta(minutes=5)):
    try:
        before = clock()
        transport = client._transport
        if (
            not scope_valid(scope, before)
            or (witness_window != timedelta(minutes=5) and not (
                witness_window == timedelta(minutes=10)
                and (workflow,prefix) in {(".github/workflows/neon-provider-backed-resume.yml","JOBSIFT_NEON_RESUME"),
                    (".github/workflows/neon-provider-backed-resume.yml","JOBSIFT_NEON_AUTO_ACTIVATE")}
            ))
            or (workflow, prefix)
            not in {
                (_WORKFLOW, "JOBSIFT_NEON_PREP"),
                (".github/workflows/neon-provider-backed-resume.yml", "JOBSIFT_NEON_RESUME"),
                (".github/workflows/neon-provider-backed-resume.yml", "JOBSIFT_NEON_AUTO_ACTIVATE"),
            }
            or type(host) is not PreparationHostPin
            or type(host.workflow_id) is not int
            or not 0 < host.workflow_id < 10**19
            or type(host.environment_id) is not int
            or not 0 < host.environment_id < 10**19
            or host.environment_id in _OTHER_PROTECTED_ENV_IDS
            or host.owner_verified_no_admin_bypass is not True
            or host.owner_verified_no_secret_shadow is not True
            or host.reviewed_configuration_sha256 != _reviewed_configuration(host)
            or _digest(asdict(host)) != scope.host_pin_sha256
            or type(host.environment_updated_at) is not str
            or not _direct_client(client, transport)
        ):
            _hold()
        run = _positive_id(scope.stage_run_id)
        pinned_time = datetime.fromisoformat(host.environment_updated_at)
        captured = datetime.fromisoformat(host.captured_at)
        witness_expires = captured + witness_window
        if (
            not _utc(pinned_time)
            or not _utc(captured)
            or not pinned_time
            <= captured
            <= scope.approved_at
            <= before
            < scope.deadline
            <= witness_expires
        ):
            _hold()
        fixed = {
            "GITHUB_ACTIONS": "true",
            "GITHUB_EVENT_NAME": "workflow_dispatch",
            "GITHUB_REPOSITORY": _REPO,
            "GITHUB_REPOSITORY_ID": str(_REPO_ID),
            "GITHUB_REPOSITORY_OWNER_ID": str(OWNER_ID),
            "GITHUB_ACTOR_ID": str(OWNER_ID),
            "GITHUB_ACTOR": "NicoCipher",
            "GITHUB_TRIGGERING_ACTOR": "NicoCipher",
            "GITHUB_REF": "refs/heads/main",
            "GITHUB_RUN_ATTEMPT": "1",
            "GITHUB_RUN_ID": scope.stage_run_id,
            "GITHUB_SHA": scope.stage_head_sha,
            "GITHUB_WORKFLOW_SHA": scope.stage_head_sha,
            "GITHUB_WORKFLOW_REF": f"{_REPO}/{workflow}@refs/heads/main",
            prefix + "_HOST_PIN_SHA256": scope.host_pin_sha256,
            prefix + "_SCOPE_SHA256": _digest(asdict(scope)),
            prefix + "_APPROVAL_SHA256": scope.approval_sha256,
        }
        if any(env.get(name) != value for name, value in fixed.items()):
            _hold()
        token = env.get("GITHUB_TOKEN")
        latest = before

        def get(path, array=False):
            nonlocal latest
            now = clock()
            if (
                not scope_valid(scope, now)
                or now < latest
                or now >= witness_expires
                or not _direct_client(client, transport)
            ):
                _hold()
            result = _api(client, token, "GET", _PREFIX + path, array=array, require_uncached=True)
            ended = clock()
            if not scope_valid(scope, ended) or ended < now or ended >= witness_expires:
                _hold()
            latest = ended
            return result

        info = get(f"/actions/runs/{run}")
        if (
            type(info.get("id")) is not int
            or info["id"] != run
            or type(info.get("workflow_id")) is not int
            or info["workflow_id"] != host.workflow_id
            or type(info.get("run_attempt")) is not int
            or info["run_attempt"] != 1
            or info.get("event") != "workflow_dispatch"
            or info.get("head_branch") != "main"
            or info.get("head_sha") != scope.stage_head_sha
            or info.get("path") not in {workflow, workflow + "@main"}
            or info.get("status") != "in_progress"
            or "conclusion" not in info
            or info["conclusion"] is not None
            or not _repo(info.get("repository"))
            or not _repo(info.get("head_repository"))
            or not _owner(info.get("actor"))
            or not _owner(info.get("triggering_actor"))
        ):
            _hold()
        ref = get("/git/ref/heads/main")
        if (
            ref.get("ref") != "refs/heads/main"
            or type(ref.get("object")) is not dict
            or ref["object"].get("type") != "commit"
            or ref["object"].get("sha") != scope.stage_head_sha
        ):
            _hold()
        settings = get("/environments/" + _ENVIRONMENT)
        if (
            type(settings.get("id")) is not int
            or settings["id"] != host.environment_id
            or settings.get("name") != _ENVIRONMENT
            or settings.get("updated_at") != host.environment_updated_at
            or ("can_admins_bypass" in settings and settings["can_admins_bypass"] is not False)
            or settings.get("deployment_branch_policy")
            != {"protected_branches": False, "custom_branch_policies": True}
        ):
            _hold()
        rules = settings.get("protection_rules")
        if (
            type(rules) is not list
            or len(rules) != 2
            or any(type(rule) is not dict for rule in rules)
            or {rule.get("type") for rule in rules} != {"required_reviewers", "branch_policy"}
        ):
            _hold()
        reviewers = next(rule for rule in rules if rule["type"] == "required_reviewers")
        rows = reviewers.get("reviewers")
        if (
            reviewers.get("prevent_self_review") is not False
            or type(rows) is not list
            or len(rows) != 1
            or type(rows[0]) is not dict
            or rows[0].get("type") != "User"
            or not _owner(rows[0].get("reviewer"))
        ):
            _hold()
        restriction = get("/environments/" + _ENVIRONMENT + "/deployment-branch-policies")
        policies = restriction.get("branch_policies")
        if (
            type(restriction.get("total_count")) is not int
            or restriction["total_count"] != 1
            or type(policies) is not list
            or len(policies) != 1
            or type(policies[0]) is not dict
            or policies[0].get("name") != "main"
            or policies[0].get("type") != "branch"
        ):
            _hold()
        approvals = get(f"/actions/runs/{run}/approvals", array=True)
        if type(approvals) is not list or len(approvals) != 1 or type(approvals[0]) is not dict:
            _hold()
        row = approvals[0]
        targets = row.get("environments")
        if (
            row.get("state") != "approved"
            or not _owner(row.get("user"))
            or type(targets) is not list
            or len(targets) != 1
            or type(targets[0]) is not dict
            or type(targets[0].get("id")) is not int
            or targets[0]["id"] != host.environment_id
            or targets[0].get("name") != _ENVIRONMENT
            or targets[0].get("updated_at") != host.environment_updated_at
        ):
            _hold()
        return latest, witness_expires
    except Exception:  # noqa: BLE001 -- no protected record or token in logs.
        _hold()


def verify_preparation_owner_run(client, env, *, scope, approval, host, clock):
    try:
        if (
            not _scope_valid(scope, clock())
            or type(approval) is not ManagedCandidateApproval
            or approval.action != "prepare_one"
            or _digest(asdict(approval)) != scope.approval_sha256
        ):
            _hold()
        latest, witness_expires = _verify_same_environment_run(
            client,
            env,
            scope=scope,
            host=host,
            clock=clock,
            workflow=_WORKFLOW,
            prefix="JOBSIFT_NEON_PREP",
            scope_valid=_scope_valid,
        )
        return _PreparationOwnerGate(scope, approval, latest, witness_expires, clock)
    except Exception:  # noqa: BLE001 -- no protected record or token in logs.
        _hold()
