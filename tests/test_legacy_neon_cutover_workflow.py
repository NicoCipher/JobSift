"""Existing legacy workflow cutover guard: no live dispatch or resource access."""
import re
import subprocess
from pathlib import Path

import pytest

WORKFLOWS = Path(__file__).resolve().parents[1] / '.github/workflows'
JOBS = {
    'client-delivery-control': ('control',),
    'client-review-batch': ('review',),
    'configure-client-delivery-profile': ('configure',),
    'database-maintenance': ('prune',),
    'live-jobs': ('run',),
    'live-source-discovery': ('discover-and-admit',),
    'refresh-live-inventory': ('plan', 'persist-and-deliver', 'consume-prepared-auto-proof', 'operator-snapshot'),
    'register-client-sheet': ('register',),
}
MAPPING = "JOBSIFT_NEON_TRANSFER_GUARD: ${{ vars.JOBSIFT_NEON_TRANSFER_GUARD || 'false' }}"
GATE = """        shell: bash
        run: |
          case "$JOBSIFT_NEON_TRANSFER_GUARD" in
            false) ;;
            *) echo 'Protected transfer admission held.' >&2; exit 2 ;;
          esac

"""


def _jobs(workflow):
    parts = re.split(r'(?m)(^  [A-Za-z0-9_-]+:\n)', workflow)
    return {parts[i].strip()[:-1]: parts[i + 1] for i in range(1, len(parts), 2)}


@pytest.mark.parametrize(('workflow', 'names'), JOBS.items())
def test_ordinary_database_worker_has_first_step_guard_and_exact_environment(workflow, names):
    jobs = _jobs((WORKFLOWS / f'{workflow}.yml').read_text())
    for name in names:
        job = jobs[name]
        before, steps = job.split('    steps:\n', 1)
        assert f'      {MAPPING}\n' in before
        assert before.count(MAPPING) == 1
        extra = '        if: ${{ inputs.validate != true }}\n' if workflow == 'live-jobs' else ''
        assert steps.startswith('      - name: Hold unadmitted Neon work\n        id: legacy_neon_admission\n' + extra + GATE)
        # The validation exception is SQLite-only and clears the Neon target.
        if workflow == 'live-jobs':
            assert 'echo "JOBSIFT_PERSISTENCE_BACKEND=sqlite" >> "$GITHUB_ENV"' in steps
            assert 'echo "NEON_DATABASE_URL=" >> "$GITHUB_ENV"' in steps


def test_pinned_canonical_profile_gate_does_not_export_guard_into_exception():
    job = _jobs((WORKFLOWS / 'client-delivery-control.yml').read_text())['canonical-display-once']
    before, steps = job.split('    steps:\n', 1)
    assert 'JOBSIFT_NEON_TRANSFER_GUARD' not in before
    assert steps.startswith('      - name: Hold unadmitted Neon work\n        id: legacy_neon_admission\n        env:\n'
                            + f'          {MAPPING}\n' + GATE)
    assert job.count(MAPPING) == 1


@pytest.mark.parametrize(('value', 'ret'), [('false', 0), ('true', 2), ('', 2), ('False', 2), ('invalid', 2)])
def test_gate_actual_shell_holds_non_false_without_echoing_value(value, ret):
    script = '\n'.join(line[10:] for line in GATE.splitlines()[2:] if line.strip())
    result = subprocess.run(['bash', '-c', script], env={'JOBSIFT_NEON_TRANSFER_GUARD': value},
                            capture_output=True, text=True, check=False)
    assert result.returncode == ret
    assert result.stdout == ''
    assert result.stderr == ('Protected transfer admission held.\n' if ret else '')


@pytest.mark.parametrize(
    ('workflow', 'name', 'step'),
    [('client-delivery-control', 'control', 'Emit authoritative operator state'),
     ('configure-client-delivery-profile', 'configure', 'Emit authoritative operator state'),
     ('refresh-live-inventory', 'persist-and-deliver', 'Prune stale inventory'),
     ('live-source-discovery', 'discover-and-admit', 'Summarize source coverage')],
)
def test_failure_cleanup_does_not_bypass_first_step_hold(workflow, name, step):
    job = _jobs((WORKFLOWS / f'{workflow}.yml').read_text())[name]
    following = job.split(f'      - name: {step}\n', 1)[1].splitlines()[0]
    assert 'always()' in following
    assert "steps.legacy_neon_admission.outcome == 'success'" in following
