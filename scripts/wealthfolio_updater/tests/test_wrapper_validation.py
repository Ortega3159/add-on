"""Offline tests of validate.sh's aggregation and of the manual development
workflow's contract. The real check scripts are replaced by stubs that only
return a chosen exit status, so no container or network is used."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
CI = REPO / "scripts/ci"
WORKFLOW = (REPO / ".github/workflows/wrapper-validation.yml").read_text()

STUBS = ("static", "smoke", "migrate", "apparmor", "mcpcfg", "keydur", "negatives", "classify-test")


class ValidateAggregationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="vw-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.ci = self.tmp / "ci"
        shutil.copytree(CI, self.ci, ignore=shutil.ignore_patterns("*.sh"))
        for name in ("lib.sh", "validate.sh"):
            shutil.copy(CI / name, self.ci / name)
        self.calls = self.tmp / "calls"
        for stub in STUBS:
            path = self.ci / f"{stub}.sh"
            var = "STUB_" + stub.upper().replace("-", "_")
            path.write_text(
                "#!/usr/bin/env bash\n"
                f'echo {stub} >> "{self.calls}"\n'
                f'rc=${{{var}:-0}}\n'
                f'[ "${{{var}_NOLINE:-}}" = 1 ] || '
                f'echo "CI_RESULT check={stub} class=X code=$rc reason=\\"stub\\""\n'
                "exit $rc\n"
            )
        self.tracker = self.tmp / "tracker"
        shutil.copytree(REPO / "tracker", self.tracker)

    def run_validate(self, *flags, **stub_codes):
        env = {**os.environ, **{f"STUB_{k.upper()}": str(v) for k, v in stub_codes.items()}}
        env.pop("GITHUB_STEP_SUMMARY", None)
        result = self.tmp / "result.json"
        proc = subprocess.run(
            ["bash", str(self.ci / "validate.sh"), "--candidate", str(self.tracker),
             "--origin", str(self.tracker), "--arch", "native",
             "--result-file", str(result), *flags],
            env=env, capture_output=True, text=True, timeout=120,
        )
        ran = self.calls.read_text().split() if self.calls.exists() else []
        verdict = json.loads(result.read_text())["verdict"] if result.exists() else None
        return proc.returncode, ran, verdict

    def test_default_invocation_does_not_run_regression_checks(self):
        rc, ran, _ = self.run_validate()
        self.assertEqual((rc, ran), (0, ["static", "smoke", "migrate", "apparmor"]))

    def test_regression_flag_adds_exactly_the_two_checks_in_order(self):
        rc, ran, _ = self.run_validate("--regression")
        self.assertEqual(rc, 0)
        self.assertEqual(ran, ["static", "smoke", "migrate", "apparmor", "mcpcfg", "keydur"])

    def test_every_regression_failure_class_is_the_final_verdict(self):
        for check in ("mcpcfg", "keydur"):
            for code in (10, 20, 30, 31, 32, 40):
                with self.subTest(check=check, code=code):
                    rc, _, verdict = self.run_validate("--regression", **{check: code})
                    self.assertEqual((rc, verdict), (code, code))

    def test_unknown_or_missing_regression_result_is_never_a_pass(self):
        rc, _, _ = self.run_validate("--regression", keydur=7)
        self.assertEqual(rc, 20)
        rc, _, _ = self.run_validate("--regression", mcpcfg_noline=1)  # exit 0 but no result line
        self.assertEqual(rc, 20)

    def test_regression_failure_without_flag_is_not_observed(self):
        rc, ran, _ = self.run_validate(mcpcfg=10, keydur=10)
        self.assertEqual(rc, 0)
        self.assertNotIn("mcpcfg", ran)

    def test_precedence_is_preserved_with_regression_results(self):
        self.assertEqual(self.run_validate("--regression", static=10, keydur=40)[0], 10)
        self.assertEqual(self.run_validate("--regression", apparmor=40, mcpcfg=20)[0], 20)
        self.assertEqual(self.run_validate("--regression", apparmor=40, keydur=30)[0], 40)
        self.assertEqual(self.run_validate("--regression", smoke=10, keydur=20)[0], 10)

    def test_self_test_failure_is_reflected_in_the_exit_status(self):
        self.assertEqual(self.run_validate("--self-test")[0], 0)
        for stub in ("negatives", "classify_test"):
            with self.subTest(stub=stub):
                rc, _, verdict = self.run_validate("--regression", "--self-test", **{stub: 1})
                self.assertEqual((rc, verdict), (20, 20))

    def test_self_test_never_masks_or_downgrades_a_candidate_failure(self):
        rc, _, _ = self.run_validate("--regression", "--self-test", keydur=10, negatives=1)
        self.assertEqual(rc, 10)
        rc, _, _ = self.run_validate("--self-test", apparmor=40)
        self.assertEqual(rc, 40)  # a passing self-test leaves the verdict alone
        rc, _, _ = self.run_validate("--self-test", apparmor=40, negatives=1)
        self.assertEqual(rc, 20)  # an untrusted harness is worse than "unsupported"

    def test_self_test_runs_only_when_requested(self):
        _, ran, _ = self.run_validate("--regression")
        self.assertNotIn("negatives", ran)
        self.assertNotIn("classify-test", ran)


class DevelopmentWorkflowContractTests(unittest.TestCase):
    def test_validate_step_requests_regression_and_self_test_on_native_arch(self):
        step = WORKFLOW.split("bash scripts/ci/validate.sh", 1)[1]
        for flag in ("--candidate tracker", "--arch native", "--regression", "--self-test", "--result-file"):
            self.assertIn(flag, step)
        self.assertNotIn("--arch amd64", step)

    def test_triggers_permissions_and_matrix_are_unchanged(self):
        self.assertIn("permissions:\n  contents: read", WORKFLOW)
        self.assertNotIn("contents: write", WORKFLOW)
        self.assertNotIn("pull_request_target", WORKFLOW)
        for os_name in ("ubuntu-24.04", "ubuntu-24.04-arm"):
            self.assertIn(f"- {os_name}", WORKFLOW)
        self.assertIn("fail-fast: false", WORKFLOW)
        self.assertIn("branches-ignore:", WORKFLOW)
        self.assertIn("persist-credentials: false", WORKFLOW)
        self.assertNotIn("persist-credentials: true", WORKFLOW)

    def test_migration_origin_handling_is_unchanged(self):
        for text in ("--origin \"$RUNNER_TEMP/origin/tracker\"", "--origin-id main",
                     "git archive \"$ORIGIN_SHA\" tracker", "needs.origin.outputs.sha"):
            self.assertIn(text, WORKFLOW)

    def test_nothing_hides_a_failure(self):
        for text in ("continue-on-error", "|| true", "set +e"):
            self.assertNotIn(text, WORKFLOW)
        self.assertNotIn("${{", re.sub(r"(?s)env:.*?run:", "run:", WORKFLOW.split("bash scripts/ci/validate.sh", 1)[1]))


if __name__ == "__main__":
    unittest.main()
