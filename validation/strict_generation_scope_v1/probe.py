"""Disposable entrypoints over JobSift's read-only generation-scope evidence."""

from job_scout.strict_generation_scope import (
    Binding,
    FileSnapshot,
    Proof,
    inspect_postgres,
    inspect_sqlite,
)

__all__ = ["Binding", "FileSnapshot", "Proof", "inspect_postgres", "inspect_sqlite"]
