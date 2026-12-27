"""Default-off, single-process maintenance workflow configuration (no Actions calls)."""

import hashlib
import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/database-maintenance.yml"
INSTALLER = """      # Optional telemetry must never prevent the existing retention pass.
      - name: Install optional error monitoring
        id: install_monitoring
        if: >-
          github.repository == 'NicoCipher/JobSift' &&
          github.ref == 'refs/heads/main' &&
          github.run_attempt == '1' &&
          vars.JOBSIFT_SENTRY_MAINTENANCE_ENABLED == 'true'
        continue-on-error: true
        env:
          NEON_DATABASE_URL: ""
        run: python -m pip install -e '.[monitoring]'

"""
TRANSFER_ENV = "      JOBSIFT_NEON_TRANSFER_GUARD: ${{ vars.JOBSIFT_NEON_TRANSFER_GUARD || 'false' }}\n"
TRANSFER_GATE = """      - name: Hold unadmitted Neon work
        id: legacy_neon_admission
        shell: bash
        run: |
          case "$JOBSIFT_NEON_TRANSFER_GUARD" in
            false) ;;
            *) echo 'Protected transfer admission held.' >&2; exit 2 ;;
          esac

"""
PRUNE_ENV = """        env:
          JOBSIFT_SENTRY_ENABLED: ${{ steps.install_monitoring.outcome == 'success' && 'true' || '' }}
          JOBSIFT_SENTRY_DSN: ${{ steps.install_monitoring.outcome == 'success' && secrets.JOBSIFT_SENTRY_DSN || '' }}
          JOBSIFT_SENTRY_APPROVED_DSN_SHA256: ${{ steps.install_monitoring.outcome == 'success' && secrets.JOBSIFT_SENTRY_APPROVED_DSN_SHA256 || '' }}
"""


def test_only_existing_prune_step_receives_monitoring_secrets():
    source = WORKFLOW.read_text()
    assert source.count(INSTALLER) == 1
    assert source.count("      - name: Prune expired inventory\n" + PRUNE_ENV) == 1
    # Exact original workflow bytes reconstruct after deleting only the added
    # optional installer and three step-scoped env references. This pins every
    # existing trigger/input, concurrency/permissions/job env, command and output.
    assert source.count(TRANSFER_ENV) == 1
    assert source.count(TRANSFER_GATE) == 1
    baseline = (source.replace(INSTALLER, "").replace(PRUNE_ENV, "")
                .replace(TRANSFER_ENV, "").replace(TRANSFER_GATE, ""))
    assert hashlib.sha256(baseline.encode()).hexdigest() == (
        "bfb0356b4e33835d88d2e6949ea9d447c3ca363d9919319d2163570f0af788fc"
    )
    assert not re.search(r"^\s*(?:run|env):[^\n]*JOBSIFT_SENTRY", baseline, re.MULTILINE)
    for file in WORKFLOW.parent.glob("*.yml"):
        if file != WORKFLOW:
            assert "JOBSIFT_SENTRY_MAINTENANCE_ENABLED" not in file.read_text()
            assert "secrets.JOBSIFT_SENTRY_DSN" not in file.read_text()
            assert "secrets.JOBSIFT_SENTRY_APPROVED_DSN_SHA256" not in file.read_text()


def test_optional_sdk_pin_is_separate_and_exact():
    metadata = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    extras = metadata["optional-dependencies"]
    assert extras["monitoring"] == ["sentry-sdk==3.1.0"]
    assert "sentry-sdk==3.1.0" in extras["service"]
    assert not any("sentry" in dep.lower() for dep in metadata["dependencies"])
    for name in ("sheets", "cloud", "postgres", "dev"):
        assert not any("sentry" in dep.lower() for dep in extras[name])
