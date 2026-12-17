"""One-use scheduled inventory pilot. No credentials, DB or provider calls here."""
import json
import os
import re
from pathlib import Path
from threading import Lock

from job_scout.production_registry import CollectionShardManifest

MAX_BOARDS = 453
MAX_REQUESTS = 1200
# One ordinary board request reserved first; spend the remaining bounded
# allowance proportionately on the native multipage/detail providers.
_EXTRA_WEIGHTS = {"ashby": 1, "greenhouse": 2, "lever": 2, "smartrecruiters": 2, "workday": 10, "workable": 2}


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


def allocations(manifest):
    sizes = {s.shard_id: len(s.target_identities) for s in manifest.shards}
    if not sizes or sum(sizes.values()) > MAX_BOARDS:
        raise ValueError("pilot board budget unavailable")
    weights = {
        s.shard_id: sizes[s.shard_id] * _EXTRA_WEIGHTS[s.source] for s in manifest.shards
    }
    remainder = MAX_REQUESTS - sum(sizes.values())
    weight_total = sum(weights.values())
    if weight_total:
        extras = {k: remainder * w // weight_total for k, w in weights.items()}
        left = remainder - sum(extras.values())
        ordered = sorted(
            (k for k, w in weights.items() if w),
            key=lambda k: (-(remainder * weights[k] % weight_total), k),
        )
        for k in ordered[:left]:
            extras[k] += 1
        sizes = {k: n + extras[k] for k, n in sizes.items()}
    assert sum(sizes.values()) <= MAX_REQUESTS
    return sizes


class RequestMeter:
    """Per-shard hard ceiling; hook runs before each HTTPX request including redirects."""
    def __init__(self, limit):
        if not 1 <= limit <= MAX_REQUESTS:
            raise ValueError("invalid pilot request allocation")
        self.limit = limit
        self.sent = 0
        self.exhausted = False
        self._lock = Lock()

    def reserve(self, _request):
        with self._lock:
            if self.sent >= self.limit:
                self.exhausted = True
                raise RuntimeError("pilot request allocation exhausted")
            self.sent += 1

    def attach(self, client):
        if client is None:
            raise ValueError("pilot collector has no metered HTTP client")
        client.event_hooks["request"].append(self.reserve)

    def receipt(self, proof, shard_id):
        return {
            "run_id": proof["binding"]["run_id"], "run_attempt": "1",
            "manifest_sha256": proof["manifest_sha256"], "shard_id": shard_id,
            "limit": self.limit, "charged_requests": self.sent, "exhausted": self.exhausted,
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
        or proof["allocations"] != allocations(manifest)
        or not proof["replacement_routes"]
    ):
        raise ValueError("pilot proof is not bound to this budgeted manifest")
    selected = {k for s in manifest.shards for k in s.target_identities}
    replaced = set(proof["replacement_routes"])
    displaced = set(proof["displaced_routes"])
    if not replaced <= selected or displaced & selected or len(replaced) != len(displaced):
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
            or not 0 <= row["charged_requests"] <= proof["allocations"][k]
            or row["limit"] != proof["allocations"][k]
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
    args = parser.parse_args()
    manifest = CollectionShardManifest.model_validate_json(
        (args.plan_dir / "manifest.json").read_text()
    )
    proof = load_proof(args.plan_dir / "repeat-invalid-pilot.json", manifest)
    if proof is not None:
        print(json.dumps({"pilot_charged_requests": check_receipts(proof, args.receipts)}))


if __name__ == "__main__":
    main()
