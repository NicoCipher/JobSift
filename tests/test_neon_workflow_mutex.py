"""Static staging proof: one existing mutex for each enabled repository DB job.

These assertions cover workflow definitions, not live enablement, credentials,
external consumers, transfer metering or provider-side suspension.
"""

import re
import subprocess
import unittest
from pathlib import Path
from textwrap import dedent

ROOT = Path(__file__).resolve().parents[1] / ".github/workflows"
SECRET = "NEON_DATABASE_URL: ${{ secrets.NEON_DATABASE_URL }}"
MUTEX = "jobsift-client-delivery-mutation"
INVENTORY = "jobsift-live-inventory-refresh"


def blocks(name):
    source = (ROOT / f"{name}.yml").read_text()
    outer, jobs = source.split("\njobs:\n", 1)
    matches = list(re.finditer(r"^  ([a-z][a-z0-9-]*):\s*$", jobs, re.MULTILINE))
    return outer, {match.group(1): jobs[match.end():matches[index + 1].start()]
                   if index + 1 < len(matches) else jobs[match.end():]
                   for index, match in enumerate(matches)}


def group(text, depth):
    space = " " * depth
    result = re.search(rf"^{space}concurrency:\n(?:{space}  #.*\n)*{space}  group: (.+)$", text, re.MULTILINE)
    return result.group(1) if result else None


def has_mutex(text, depth):
    space = " " * depth
    return f"{space}concurrency:\n{space}  group: {MUTEX}\n{space}  queue: max\n{space}  cancel-in-progress: false" in text


class NeonWorkflowMutexTests(unittest.TestCase):
    def test_all_eleven_workflow_consumers_are_enumerated(self):
        expected = {
            "refresh-live-inventory": {"plan", "persist-and-deliver", "consume-prepared-auto-proof", "operator-snapshot"},
            "live-source-discovery": {"discover-and-admit"},
            "database-maintenance": {"prune"},
            "live-jobs": {"run"},
            "client-delivery-control": {"control"},
            "client-review-batch": {"review"},
            "configure-client-delivery-profile": {"configure"},
            "register-client-sheet": {"register"},
            "diagnose-neon-target": {"inspect"},
            "operator-client-provision": {"provision"},
            "operator-health-check": {"provision"},
        }
        found = {}
        for path in ROOT.glob("*.yml"):
            if SECRET in path.read_text():
                outer, jobs = blocks(path.stem)
                self.assertNotIn(SECRET, outer)
                found[path.stem] = {name for name, text in jobs.items() if SECRET in text}
        self.assertEqual(found, expected)

    def test_db_jobs_use_common_mutex_without_nested_same_group(self):
        for workflow, names, outer_group in (
            ("refresh-live-inventory", {"plan", "persist-and-deliver", "consume-prepared-auto-proof", "operator-snapshot"}, INVENTORY),
            ("live-source-discovery", {"discover-and-admit"}, "jobsift-live-source-discovery"),
            ("register-client-sheet", {"register"}, "jobsift-client-sheet-registration"),
        ):
            with self.subTest(workflow=workflow):
                outer, jobs = blocks(workflow)
                self.assertEqual(group(outer, 0), outer_group)
                self.assertNotEqual(outer_group, MUTEX)
                for name in names:
                    self.assertTrue(has_mutex(jobs[name], 4), name)
                if workflow == "refresh-live-inventory":
                    # Collection uses artifacts, not the DB; do not serialize the shards.
                    self.assertNotIn(SECRET, jobs["collect"])
                    self.assertIsNone(group(jobs["collect"], 4))
        for workflow, name in (("database-maintenance", "prune"), ("client-review-batch", "review"),
                               ("configure-client-delivery-profile", "configure")):
            outer, jobs = blocks(workflow)
            self.assertTrue(has_mutex(outer, 0), workflow)
            self.assertIsNone(group(jobs[name], 4))

    def test_existing_conditional_lock_order_and_validation_isolation(self):
        outer, jobs = blocks("client-delivery-control")
        self.assertEqual(group(outer, 0), "${{ inputs.operation == 'run-now' && 'jobsift-live-inventory-refresh' || 'jobsift-client-delivery-mutation' }}")
        self.assertEqual(group(jobs["control"], 4), "${{ inputs.operation == 'run-now' && 'jobsift-client-delivery-mutation' || format('jobsift-control-job-{0}', github.run_id) }}")
        outer, jobs = blocks("live-jobs")
        self.assertEqual(group(outer, 0), "${{ inputs.validate && 'jobsift-live-validation' || 'jobsift-live-inventory-refresh' }}")
        self.assertEqual(group(jobs["run"], 4), "${{ inputs.validate && format('jobsift-validation-job-{0}', github.run_id) || 'jobsift-client-delivery-mutation' }}")
        # Each branch has distinct outer/inner group and production ordering.
        self.assertNotEqual(INVENTORY, MUTEX)
        self.assertNotEqual("jobsift-live-validation", "jobsift-validation-job-{0}")

    def test_unapproved_direct_and_legacy_provisioning_jobs_are_statically_held(self):
        for workflow, disabled in (("diagnose-neon-target", "inspect"),
                                   ("operator-client-provision", "provision"),
                                   ("operator-health-check", "provision")):
            with self.subTest(workflow=workflow):
                _, jobs = blocks(workflow)
                self.assertEqual(set(jobs), {"admission-held", disabled})
                self.assertIn("\n    if: ${{ false }}\n", jobs[disabled])
                held = jobs["admission-held"]
                self.assertNotIn("secrets.", held)
                self.assertNotIn("uses:", held)
                self.assertNotIn("env:", held)
                self.assertIn("permissions: {}", held)
                shell = dedent(held.split("        run: |\n", 1)[1])
                result = subprocess.run(["bash", "-eu", "-c", shell], env={"PATH": "/usr/bin:/bin"},
                                        capture_output=True, text=True, check=False)  # noqa: S603 -- fixed static hold only.
                self.assertEqual(result.returncode, 1)
                self.assertIn("admission is held", result.stdout)
                self.assertEqual(result.stderr, "")


if __name__ == "__main__":
    unittest.main()
