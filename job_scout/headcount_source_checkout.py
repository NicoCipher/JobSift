"""Verify the approved source checkout before installing or invoking the runner.

Only frontend-directory changes may differ from the exact reviewed source commit.
This verifies repository code equivalence, not immutable third-party dependencies.
The protected workflow executes the preinstall copy from the approved Git object.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

_SHA = re.compile(r"[0-9a-f]{40}\Z")
_ENTRY = re.compile(rb"(040000 tree|100644 blob|100755 blob) ([0-9a-f]{40})\t([^\x00\r\n\t/]+)\Z")


def _held():
    raise ValueError("approved source checkout held")


def _git(root, *args):
    result = subprocess.run(["git", "-C", str(root), *args], check=True, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, timeout=10)
    if len(result.stdout) > 64 * 1024:
        _held()
    return result.stdout


def _tree(root, head):
    if not isinstance(head, str) or not _SHA.fullmatch(head):
        _held()
    if _git(root, "cat-file", "-t", head) != b"commit\n":
        _held()
    data = _git(root, "ls-tree", "-z", head)
    if not data.endswith(b"\0"):
        _held()
    result = {}
    for entry in data[:-1].split(b"\0"):
        match = _ENTRY.fullmatch(entry)
        if not match or match[3] in result:
            _held()
        kind, identity, name = match.groups()
        result[name] = (kind, identity)
    if len(result) > 128 or result.get(b"frontend", (None,))[0] != b"040000 tree":
        _held()
    return result


def verify_source_checkout(env, *, at_approved_checkout, before_install=True):
    """Return the configured approved commit only when actual source equivalence holds."""
    approved, current = env.get("JOBSIFT_INDEX_HCL_SELF_SERVICE_HEAD", ""), env.get("GITHUB_SHA", "")
    workspace = Path(env.get("GITHUB_WORKSPACE", ""))
    if (not _SHA.fullmatch(approved) or not _SHA.fullmatch(current) or not workspace.is_absolute()
            or type(at_approved_checkout) is not bool or type(before_install) is not bool):
        _held()
    root = workspace.resolve(strict=True)
    if Path(_git(root, "rev-parse", "--show-toplevel").decode().strip()).resolve() != root:
        _held()
    expected = approved if at_approved_checkout else current
    if _git(root, "rev-parse", "HEAD").decode().strip() != expected:
        _held()
    # Before installing any package, reject *all* extra checkout inputs,
    # including ignored files. At runtime an isolated installed package is
    # used; only installation-generated untracked files may be present.
    flags = ("--untracked-files=all", "--ignored") if before_install else ("--untracked-files=no",)
    if _git(root, "status", "--porcelain", *flags):
        _held()
    first, second = _tree(root, approved), _tree(root, current)
    if set(first) != set(second):
        _held()
    if any(first[name] != second[name] for name in first if name != b"frontend"):
        _held()
    return approved


if __name__ == "__main__":
    try:
        if sys.argv[1:] not in ([], ["--approved-checkout"]):
            _held()
        verify_source_checkout(os.environ, at_approved_checkout=bool(sys.argv[1:]))
    except (OSError, ValueError, subprocess.SubprocessError):
        raise SystemExit("approved source checkout held") from None
