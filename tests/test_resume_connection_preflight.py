"""Existing resume authority; no real DNS, socket, meter or database."""

import hashlib
import socket
import stat
from dataclasses import asdict, replace
from pathlib import Path
from types import ModuleType, SimpleNamespace
from uuid import uuid4

import pytest
from test_neon_review_resume_runtime import NOW, fixture

from job_scout import neon_review_resume_launcher as launcher
from job_scout import neon_review_resume_runtime as runtime
from job_scout.delivery_profiles import delivery_profile_control_id
from job_scout.managed_review_resume import RegisteredReviewResumeApproval
from job_scout.neon_counted_connector import CountedDatabaseBinding
from job_scout.neon_counted_relay import RelayTarget
from job_scout.neon_project_meter import FreePlanObservation, ProjectTransferObservation
from job_scout.neon_provider_backed_pilot import ProviderPilotHeld, _binding_digest, _digest
from job_scout.operator_provisioning import _client_id

_REAL_CA_DIGEST = runtime._trusted_system_ca_digest


def resolved_fixture(tmp_path, monkeypatch):
    scope, old, _, _, _, recipient = fixture()
    ca = tmp_path / "ca.pem"
    ca.write_text("synthetic no-network fixture")
    monkeypatch.setattr(runtime, "_HOSTED_CA_FILE", str(ca))
    monkeypatch.setattr(runtime, "_trusted_system_ca_digest", _binding_digest)
    binding = CountedDatabaseBinding(
        RelayTarget("fixture.neon.tech", 5432),
        "neondb",
        "neondb_owner",
        "postgresql://neondb_owner:synthetic@fixture.neon.tech/neondb?sslmode=require",
        str(ca),
    )
    name = "Synthetic client"
    request = str(uuid4())
    client = _client_id(name, request)
    fields = asdict(old)
    fields.pop("paused_control_sha256")
    fields.update(
        action="resume_registered_review_one",
        client_id=client,
        destination_id="jobs",
        profile_id=delivery_profile_control_id(client, "jobs"),
        sourcing_plan_id=f"operator-{client}",
        registration_request_id=request,
        registration_request_sha256="b" * 64,
        registration_result_sha256="c" * 64,
        client_name=name,
        destination_name=f"{name} Jobs",
        tab_name="Jobs",
        header_sha256="d" * 64,
    )
    approval = RegisteredReviewResumeApproval(**fields)
    raw = asdict(scope)
    raw.pop("upstream_ip_sha256")
    raw.pop("binding_sha256")
    binding_sha = runtime._binding_identity_digest(binding)
    raw.update(
        binding_identity_sha256=binding_sha,
        approval_sha256=_digest(asdict(approval)),
        resolution_policy_sha256=runtime._resolution_policy_sha256(binding_sha),
    )
    return runtime.ResolvedReviewResumeProviderScope(**raw), approval, binding, recipient


def test_exact_resolver_selects_one_address_without_alternate_dial(tmp_path, monkeypatch):
    scope, a, binding, _ = resolved_fixture(tmp_path, monkeypatch)
    assert runtime._approval_valid(scope, a, NOW)
    calls = []

    def resolve(host):
        calls.append(host)
        return [
            [socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, ["8.8.8.8", 5432]],
            [socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, ["1.1.1.1", 5432]],
        ]

    def literal(pin, host, ip):
        calls.append((host, ip))
        assert pin.upstream_ip_sha256 == hashlib.sha256(ip.encode()).hexdigest()
        return lambda *_: None

    monkeypatch.setattr(launcher, "_dns_addresses", resolve)
    monkeypatch.setattr(launcher, "_literal_dial", literal)
    assert callable(launcher._resolved_dial(scope, binding))
    assert calls == ["fixture.neon.tech", ("fixture.neon.tech", "1.1.1.1")]


@pytest.mark.parametrize(
    "answer",
    [
        [],
        [[socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, ["127.0.0.1", 5432]]],
        [
            [socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, ["1.1.1.1", 5432]],
            [socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, ["10.0.0.1", 5432]],
        ],
        [[socket.AF_INET6, socket.SOCK_STREAM, socket.IPPROTO_TCP, ["::ffff:8.8.8.8", 5432, 0, 0]]],
        [[socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, ["1.1.1.1", 443]]],
    ],
)
def test_resolver_rejects_empty_private_mixed_mapped_or_wrong_port(tmp_path, monkeypatch, answer):
    scope, _, binding, _ = resolved_fixture(tmp_path, monkeypatch)
    monkeypatch.setattr(launcher, "_dns_addresses", lambda _: answer)
    monkeypatch.setattr(launcher, "_literal_dial", lambda *_: pytest.fail("no connection"))
    with pytest.raises(ProviderPilotHeld):
        launcher._resolved_dial(scope, binding)


@pytest.mark.parametrize(
    "mode",
    [
        "bad_binding",
        "bad_policy",
        "meter_held",
        "resolver_held",
        "regressed_clock",
        "ca_held",
        "ca_changed_after_claim",
        "valid_preclaim",
    ],
)
def test_static_binding_meter_and_resolution_before_marker(tmp_path, monkeypatch, mode):
    import sys

    scope, a, binding, recipient = resolved_fixture(tmp_path, monkeypatch)
    if mode == "bad_binding":
        binding = replace(binding, database="wrong")
    if mode == "bad_policy":
        scope = replace(scope, resolution_policy_sha256="f" * 64)
    rows = ModuleType("psycopg.rows")
    rows.dict_row = object()
    package = ModuleType("psycopg")
    package.rows = rows
    monkeypatch.setitem(sys.modules, "psycopg", package)
    monkeypatch.setitem(sys.modules, "psycopg.rows", rows)
    monkeypatch.setenv("JOBSIFT_NEON_TRANSFER_GUARD", "true")
    calls = []
    from datetime import timedelta

    now = [NOW]

    def free(*args, **kwargs):
        calls.append("free")
        if mode == "meter_held":
            raise ProviderPilotHeld("held")
        return FreePlanObservation(scope.org_id, NOW)

    def meter(*args, **kwargs):
        calls.append("meter")
        if mode == "regressed_clock":
            now[0] = NOW + timedelta(seconds=2)
        return ProjectTransferObservation(
            scope.org_id,
            scope.project_id,
            NOW.replace(day=1, hour=0),
            NOW.replace(year=2027, month=1, day=1, hour=0),
            NOW,
            NOW,
            4_700_000_000,
            4_000_000_000,
        )

    def load_binding():
        calls.append("binding")
        return binding

    def resolve(actual):
        assert actual == binding
        calls.append("resolve")
        if mode == "resolver_held":
            raise ProviderPilotHeld("held")
        if mode == "regressed_clock":
            now[0] = NOW + timedelta(seconds=1)
        return lambda *_: pytest.fail("no DB")

    def marker(actual_scope, observation, free_plan, observed):
        calls.append("marker")
        if mode == "ca_changed_after_claim":
            return runtime.ConsumedResume(
                actual_scope,
                runtime._observation_digest(observation, free_plan),
                observed,
                a.reservation_id,
            )
        raise ProviderPilotHeld("stop before marker mutation")

    if mode == "ca_held":

        def invalid_ca(_):
            raise ProviderPilotHeld("held")

        monkeypatch.setattr(runtime, "_trusted_system_ca_digest", invalid_ca)
    if mode == "ca_changed_after_claim":
        hashes = iter(["1" * 64, "2" * 64])
        monkeypatch.setattr(runtime, "_trusted_system_ca_digest", lambda _: next(hashes))

    monkeypatch.setattr(runtime, "read_free_plan_observation", free)
    monkeypatch.setattr(runtime, "read_project_transfer_observation", meter)
    with pytest.raises(ProviderPilotHeld):
        runtime.resume_provider_backed_review(
            scope=scope,
            approval=a,
            recipient=recipient,
            authorize=lambda *_: True,
            consume_once=marker,
            meter_client=object(),
            meter_api_key="synthetic",
            load_binding=load_binding,
            dial=None,
            driver=lambda **_: pytest.fail("no DB"),
            clock=lambda: now[0],
            prepare_resolved_dial=resolve,
        )
    assert (
        calls
        == {
            "bad_binding": ["binding"],
            "bad_policy": [],
            "meter_held": ["binding", "free"],
            "resolver_held": ["binding", "free", "meter", "resolve"],
            "regressed_clock": ["binding", "free", "meter", "resolve"],
            "ca_held": ["binding"],
            "ca_changed_after_claim": ["binding", "free", "meter", "resolve", "marker"],
            "valid_preclaim": ["binding", "free", "meter", "resolve", "marker"],
        }[mode]
    )


def test_resolver_subprocess_has_no_protected_environment(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setenv("JOBSIFT_NEON_PREP_METER_KEY", "synthetic-secret")

    def fake(argv, **kwargs):
        assert argv[-1] == "fixture.neon.tech"
        assert kwargs["env"] == {} and kwargs["timeout"] == 5
        return SimpleNamespace(stdout=b"[]")

    monkeypatch.setattr(launcher.subprocess, "run", fake)
    assert launcher._dns_addresses("fixture.neon.tech") == []


@pytest.mark.parametrize("bad", [None, "owner", "writable", "symlink", "parent_writable"])
def test_hosted_ca_requires_fixed_root_owned_regular_trust_store(tmp_path, monkeypatch, bad):
    _, _, binding, _ = resolved_fixture(tmp_path, monkeypatch)
    path = Path(binding.ca_file)
    original_lstat = Path.lstat

    def meta(node):
        if node != path and node not in path.parents:
            return original_lstat(node)
        mode = (stat.S_IFREG | 0o644) if node == path else (stat.S_IFDIR | 0o755)
        owner = 0
        if node == path:
            if bad == "owner":
                owner = 1000
            elif bad == "writable":
                mode |= 0o020
            elif bad == "symlink":
                mode = stat.S_IFLNK | 0o777
        elif bad == "parent_writable" and node == path.parent:
            mode |= 0o002
        return SimpleNamespace(st_mode=mode, st_uid=owner, st_size=100)

    monkeypatch.setattr(Path, "lstat", meta)
    if bad is None:
        assert _REAL_CA_DIGEST(binding) == _binding_digest(binding)
    else:
        with pytest.raises(ProviderPilotHeld):
            _REAL_CA_DIGEST(binding)


def test_queue_window_version_only_extends_exact_registered_scope(tmp_path, monkeypatch):
    from datetime import timedelta

    scope, approval, _, _ = resolved_fixture(tmp_path, monkeypatch)
    expiry = NOW + timedelta(minutes=9)
    approval = replace(approval, expires_at=expiry)
    extended = replace(scope, deadline=expiry, approval_sha256=_digest(asdict(approval)))
    queued = replace(extended, resolution_policy_sha256=runtime._resolution_policy_sha256(
        scope.binding_identity_sha256, queue_window=True))
    # An original five-minute digest cannot be reinterpreted after expiry.
    assert not runtime._approval_valid(extended, approval, NOW)
    assert runtime._approval_valid(queued, approval, NOW + timedelta(minutes=6))
    assert not runtime._approval_valid(queued, approval, expiry)
    assert not runtime._scope_valid(replace(queued, deadline=NOW + timedelta(minutes=11)), NOW)
    assert runtime._review_window(scope) == timedelta(minutes=5)
    assert runtime._review_window(queued) == timedelta(minutes=10)
    assert runtime._review_window(replace(queued, resolution_policy_sha256="0"*64)) is None

    # The real owner gate must still run; prove the wrapper gives the new
    # version only the bounded witness window and never changes the scope.
    calls = []
    moment = [NOW + timedelta(minutes=6)]
    def exact_gate(client, env, **kwargs):
        assert kwargs["scope"] == queued and kwargs["scope_valid"](queued, moment[0])
        assert kwargs["workflow"] == runtime.WORKFLOW and kwargs["prefix"] == runtime.PREFIX
        calls.append(kwargs["witness_window"])
        return moment[0], NOW + timedelta(minutes=10)
    monkeypatch.setattr(runtime, "_verify_same_environment_run", exact_gate)
    gate = runtime.verify_resume_owner_run(object(), {}, scope=queued, approval=approval, host=object(), clock=lambda:moment[0])
    assert calls == [timedelta(minutes=10)] and gate(queued, approval)
    moment[0] = expiry
    assert not gate(queued, approval)
    with pytest.raises(ProviderPilotHeld):
        runtime.verify_resume_owner_run(object(), {}, scope=extended, approval=approval, host=object(), clock=lambda:NOW)
