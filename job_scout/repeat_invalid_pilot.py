"""One-use scheduled inventory pilot. No credentials, DB or provider calls here."""
import json
import os
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Lock

import httpx

from job_scout.collectors.ashby import AshbyCollector
from job_scout.production_registry import CollectionShardManifest

# Extra reads only, not ordinary inventory traffic. Server results are limited
# to 1 MB each; reserve 2 MB each for encoding, protocol and query parameters.
RESULT_CAP = 1_000_000
READ_ALLOWANCE = 2_000_000
TRANSFER_LIMIT = 5_000_000_000
RESERVE = 1_000_000_000


def budget_ok(raw, spec, *, now=None, reporting=False):
    """Fail closed on stale/missing operator-provided management evidence.

    The normal-run allowance is separately established by the operator; this
    does not assert that delayed project-wide counters isolate this run.
    """
    try:
        data = json.loads(raw or "")
        now = now or datetime.now(UTC)
        captured = datetime.fromisoformat(data["captured_at"])
        updated = datetime.fromisoformat(data["metadata_updated_at"])
        start = datetime.fromisoformat(data["period_start"])
        end = datetime.fromisoformat(data["period_end"])
        used = data["data_transfer_bytes"]
        ordinary = data["ordinary_allowance_bytes"]
        return (
            data["spec"] == spec
            and data["telemetry_confirmed"] is True
            and data["project_id"] == "withered-sound-28731894"
            and data["org_id"] == "org-bold-cake-51406437"
            and data["limit_bytes"] == TRANSFER_LIMIT
            and start <= updated <= captured <= now < end
            and now - captured <= timedelta(minutes=15)
            and now - updated <= timedelta(minutes=30)
            and type(used) is int and used >= 0
            and type(ordinary) is int and ordinary > 0
            and used + ordinary + READ_ALLOWANCE * (1 if reporting else 2)
            <= TRANSFER_LIMIT - RESERVE
        )
    except (TypeError, ValueError, KeyError, OverflowError):
        return False


def binding(spec, env):
    """The variable names one workflow run number, never a cohort or wildcard."""
    match = re.fullmatch(r"([1-9][0-9]*):([a-f0-9]{40}):([a-f0-9]{64})", spec or "")
    if not match or (
        env.get("GITHUB_EVENT_NAME") != "schedule"
        or env.get("GITHUB_REF") != "refs/heads/main"
        or env.get("GITHUB_RUN_ATTEMPT") != "1"
        or env.get("GITHUB_RUN_NUMBER") != match[1]
        or env.get("JOBSIFT_PILOT_WORKABLE_ENABLED") == "true"
        or not re.fullmatch(r"[1-9][0-9]*", env.get("GITHUB_RUN_ID", ""))
        or env.get("GITHUB_SHA") != match[2]
    ):
        return None
    return {
        "run_id": env["GITHUB_RUN_ID"], "run_number": match[1], "run_attempt": "1",
        "sha": match[2], "pin": match[3],
    }


def allocations(manifest, replacement_routes):
    """One credit per distinct replacement, no ordinary board/request ceiling."""
    replacements = set(replacement_routes)
    if not replacements or len(replacements) != len(replacement_routes):
        raise ValueError("invalid replacement set")
    if any(not route.startswith("ashby:") or not route[6:].strip() for route in replacements):
        raise ValueError("only nonblank Ashby routes may receive replacement credit")
    result = {
        s.shard_id: sorted(replacements.intersection(s.target_identities))
        for s in manifest.shards if s.source == "ashby"
        and replacements.intersection(s.target_identities)
    }
    if sum(map(len, result.values())) != len(replacements):
        raise ValueError("replacement set outside manifest")
    return result


class ReplacementCredits:
    """Each route has exactly one send, debited BEFORE attempted transport."""
    def __init__(self, routes):
        self.routes = frozenset(routes)
        self.charged = set()
        self.exhausted = False
        self._lock = Lock()

    def reserve(self, route, _request):
        with self._lock:
            if route not in self.routes or route in self.charged:
                self.exhausted = True
                raise RuntimeError("replacement request credit exhausted")
            self.charged.add(route)

    def collector(self, target):
        route = target.target_identity
        client = httpx.Client(
            timeout=httpx.Timeout(15.0),
            headers={"User-Agent": "JobSift/0.1 (+https://github.com/NicoCipher/JobSift)"},
            transport=httpx.HTTPTransport(retries=0),
            follow_redirects=False,
            trust_env=False,
            event_hooks={"request": [lambda request: self.reserve(route, request)]},
        )
        return AshbyCollector(client=client)

    def receipt(self, proof, shard_id):
        return {
            "run_id": proof["binding"]["run_id"], "run_attempt": "1",
            "manifest_sha256": proof["manifest_sha256"], "shard_id": shard_id,
            "limit": len(self.routes), "charged_requests": len(self.charged),
            "charged_routes": sorted(self.charged), "exhausted": self.exhausted,
        }


def load_proof(path, manifest, env=None):
    path = Path(path)
    if not path.is_file():
        return None
    proof = json.loads(path.read_text())
    b = proof["binding"]
    # Reused original artifacts on a failed-job rerun cannot authorize HTTP or persistence.
    if binding(f'{b["run_number"]}:{b["sha"]}:{b["pin"]}', os.environ if env is None else env) != b:
        raise ValueError("pilot proof belongs to a different run or attempt")
    if (
        proof["manifest_sha256"] != manifest.manifest_sha256
        or proof["allocations"] != allocations(manifest, proof["replacement_routes"])
        or not proof["replacement_routes"]
    ):
        raise ValueError("pilot proof is not bound to this budgeted manifest")
    selected = {k for s in manifest.shards for k in s.target_identities}
    replaced = set(proof["replacement_routes"])
    displaced = set(proof["displaced_routes"])
    if (not replaced <= selected or displaced & selected or len(replaced) != len(displaced)
            or len(displaced) != len(proof["displaced_routes"])
            or any(not route.startswith("ashby:") for route in displaced)):
        raise ValueError("pilot selection receipt does not balance")
    return proof


def check_receipts(proof, directory):
    files = list(Path(directory).glob("*.json"))
    rows = {}
    for file in files:
        row = json.loads(file.read_text())
        k = row["shard_id"]
        if k in rows or k not in proof["allocations"] or (
            row["run_id"] != proof["binding"]["run_id"] or row["run_attempt"] != "1"
            or row["manifest_sha256"] != proof["manifest_sha256"]
            or type(row["charged_requests"]) is not int
            or row["charged_routes"] != proof["allocations"][k]
            or row["charged_requests"] != len(proof["allocations"][k])
            or row["limit"] != len(proof["allocations"][k])
            or row["exhausted"] is not False
            or row.get("completed") is not True
        ):
            raise ValueError("invalid, incomplete or exhausted pilot request receipt")
        rows[k] = row
    if set(rows) != set(proof["allocations"]):
        raise ValueError("missing pilot request receipt")
    return sum(row["charged_requests"] for row in rows.values())


def main():
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--plan-dir", type=Path, required=True)
    parser.add_argument("--receipts", type=Path, required=True)
    parser.add_argument("--shards", type=Path)
    args = parser.parse_args()
    manifest = CollectionShardManifest.model_validate_json(
        (args.plan_dir / "manifest.json").read_text()
    )
    proof = load_proof(args.plan_dir / "repeat-invalid-pilot.json", manifest)
    if proof is not None:
        report = {"pilot_charged_requests": check_receipts(proof, args.receipts),
                  "displaced_routes": proof["displaced_routes"],
                  "replacement_routes": proof["replacement_routes"]}
        if args.shards:
            from job_scout.pilot_attribution import replacement_jobs
            from job_scout.production_registry import load_production_registry
            from job_scout.shard_collection import (
                ShardCollectionArtifact,
                validate_complete_artifact_set,
            )
            artifacts = [ShardCollectionArtifact.model_validate_json(p.read_text())
                         for p in args.shards.glob("*.json")]
            validate_complete_artifact_set(
                registry=load_production_registry(args.plan_dir / "registry.json"),
                manifest=manifest, artifacts=artifacts,
            )
            counts, jobs = replacement_jobs(proof, artifacts)
            report.update(replacement_boards=counts, replacement_only_candidates=len(jobs),
                          verified_new=None)
        print(json.dumps(report, sort_keys=True))


if __name__ == "__main__":
    main()
