import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path


WORKFLOW = Path(
    ".github/workflows/wealthfolio-updater-audit.yml"
)

CHECKOUT_SHA = "3d3c42e5aac5ba805825da76410c181273ba90b1"
SETUP_PYTHON_SHA = "5fda3b95a4ea91299a34e894583c3862153e4b97"
UPLOAD_ARTIFACT_SHA = "cf430e030ddbb5b0abf93d22962f4752f3646cd9"
DOWNLOAD_ARTIFACT_SHA = "9000827ccba6bdab643e8b6fd33ac0654aef8333"

JOBS = ("plan", "validate", "publish", "report")
ALLOWED_USES = {
    f"actions/checkout@{CHECKOUT_SHA}",
    f"actions/setup-python@{SETUP_PYTHON_SHA}",
    f"actions/upload-artifact@{UPLOAD_ARTIFACT_SHA}",
    f"actions/download-artifact@{DOWNLOAD_ARTIFACT_SHA}",
}


def job_blocks(text):
    """Split the `jobs:` section into {name: block text} (2-space keys)."""
    _, _, jobs = text.partition("\njobs:\n")
    parts = re.split(r"(?m)^  ([a-z][a-z-]*):\n", jobs)
    return {parts[i]: parts[i + 1] for i in range(1, len(parts), 2)}


def run_blocks(text):
    """Yield the body of every `run:` step (single line or block)."""
    lines = text.splitlines()
    for index, line in enumerate(lines):
        match = re.match(r"^(\s*)run:\s*(.*)$", line)
        if not match:
            continue
        indent, rest = len(match.group(1)), match.group(2)
        if rest and rest not in ("|", ">", "|-", ">-"):
            yield rest
            continue
        body = []
        for follower in lines[index + 1:]:
            if follower.strip() and (len(follower) - len(follower.lstrip())) <= indent:
                break
            body.append(follower)
        yield "\n".join(body)


class UpdaterWorkflowContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = WORKFLOW.read_text(encoding="utf-8")
        cls.jobs = job_blocks(cls.text)

    # ----------------------------------------------------------- triggers
    def test_triggers_schedule_and_manual_dispatch_only(self):
        self.assertIn(
            "schedule:\n    - cron: '37 */6 * * *'\n", self.text
        )
        self.assertIn("workflow_dispatch:", self.text)
        for value in (
            "push:", "pull_request:", "pull_request_target:",
            "workflow_run:", "repository_dispatch:", "workflow_call:",
        ):
            with self.subTest(value=value):
                self.assertNotIn(value, self.text)

    def test_jobs_are_plan_validate_publish_report(self):
        self.assertEqual(tuple(self.jobs), JOBS)

    # ---------------------------------------------------------- permissions
    def test_workflow_default_is_read_only(self):
        head = self.text.split("\njobs:\n")[0]
        self.assertIn("permissions:\n  contents: read\n", head)
        self.assertEqual(head.count("permissions:"), 1)
        self.assertNotIn("contents: write", head)

    def test_only_publish_can_write(self):
        self.assertEqual(self.text.count("contents: write"), 1)
        self.assertIn("contents: write", self.jobs["publish"])
        for name in ("plan", "validate"):
            with self.subTest(job=name):
                self.assertIn("permissions:\n      contents: read\n", self.jobs[name])
                self.assertNotIn("write", self.jobs[name])
        self.assertIn("permissions: {}", self.jobs["report"])

    def test_no_other_privileges_are_requested(self):
        for value in (
            "permissions: read-all", "permissions: write-all", "packages:",
            "issues:", "pull-requests:", "id-token:", "actions: write",
            "checks: write", "deployments:", "statuses:", "attestations:",
        ):
            with self.subTest(value=value):
                self.assertNotIn(value, self.text)

    # ------------------------------------------------------ target refs
    def test_jobs_only_run_for_main_or_the_exact_rehearsal_branch(self):
        condition = (
            "github.ref_type == 'branch' &&\n"
            "      (github.ref == 'refs/heads/main' ||\n"
            "      github.ref == 'refs/heads/rehearsal/validated-updates')"
        )
        self.assertIn(condition, self.jobs["plan"])
        for name in ("validate", "publish"):
            self.assertIn("needs.plan.outputs.state == 'candidate'", self.jobs[name])
        refs = set(re.findall(r"refs/heads/[A-Za-z0-9/_.-]+", self.text))
        self.assertEqual(
            refs,
            {"refs/heads/main", "refs/heads/rehearsal/validated-updates"},
        )

    def test_concurrency_is_per_ref_and_never_cancels_a_publication(self):
        self.assertIn(
            "concurrency:\n"
            "  group: wealthfolio-updater-${{ github.ref }}\n"
            "  cancel-in-progress: false\n",
            self.text,
        )

    def test_runner_and_timeouts_are_explicit(self):
        self.assertIn("runs-on: ubuntu-24.04", self.jobs["plan"])
        self.assertIn("timeout-minutes: 10", self.jobs["plan"])
        self.assertIn("timeout-minutes: 30", self.jobs["validate"])
        self.assertIn("timeout-minutes: 10", self.jobs["publish"])

    # ----------------------------------------------------------- actions
    def test_only_expected_external_actions_are_used_and_all_are_pinned(self):
        uses = [
            line.strip()[len("uses: "):]
            for line in self.text.splitlines()
            if line.strip().startswith("uses:")
        ]
        self.assertTrue(uses)
        self.assertLessEqual(set(uses), ALLOWED_USES)
        for entry in uses:
            with self.subTest(entry=entry):
                self.assertRegex(
                    entry, r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+@[0-9a-f]{40}$"
                )

    def test_credentials_persist_only_in_the_publish_checkout(self):
        self.assertEqual(self.text.count("persist-credentials: true"), 1)
        self.assertIn("persist-credentials: true", self.jobs["publish"])
        for name in ("plan", "validate"):
            self.assertIn("persist-credentials: false", self.jobs[name])
            self.assertNotIn("persist-credentials: true", self.jobs[name])

    def test_python_is_exact_and_not_cached(self):
        self.assertEqual(self.text.count("python-version: '3.14.2'"), 3)
        self.assertEqual(self.text.count("check-latest: false"), 3)
        self.assertNotIn("cache:", self.text)

    # -------------------------------------------------------------- plan
    def test_offline_suite_runs_before_discovery(self):
        plan = self.jobs["plan"]
        tests = plan.find(
            "python -m unittest discover "
            "-s scripts/wealthfolio_updater/tests -p 'test_*.py'"
        )
        discovery = plan.find("candidate_cli plan")
        self.assertNotEqual(tests, -1)
        self.assertNotEqual(discovery, -1)
        self.assertLess(tests, discovery)

    def test_plan_uses_the_exact_checkout_sha_and_never_writes_the_repo(self):
        plan = self.jobs["plan"]
        self.assertIn("ref: ${{ github.sha }}", plan)
        self.assertIn('--expected-git-sha "$BASE_SHA"', plan)
        self.assertIn('--output-dir "$RUNNER_TEMP/candidate"', plan)
        for forbidden in ("git commit", "git push", "git add", "git config"):
            self.assertNotIn(forbidden, plan)

    def test_read_only_token_is_confined_to_the_plan_discovery_step(self):
        self.assertEqual(self.text.count("WEALTHFOLIO_UPDATER_GITHUB_TOKEN"), 1)
        plan = self.jobs["plan"]
        step = plan.split("id: plan", 1)[1].split("run:", 1)[0]
        self.assertIn(
            "WEALTHFOLIO_UPDATER_GITHUB_TOKEN: ${{ github.token }}", step
        )
        self.assertEqual(self.text.count("github.token"), 1)
        self.assertNotIn("secrets.", self.text)
        self.assertNotIn("GITHUB_TOKEN", self.text.replace("WEALTHFOLIO_UPDATER_GITHUB_TOKEN", ""))
        self.assertIn("vars.WEALTHFOLIO_UPDATER_AUTH || 'token'", step)

    def test_candidate_artifact_is_data_only_and_short_lived(self):
        plan = self.jobs["plan"]
        self.assertEqual(self.text.count("upload-artifact@"), 1)
        upload = plan.split("id: upload", 1)[1]
        for line in (
            "if: steps.plan.outputs.state == 'candidate'",
            "path: ${{ runner.temp }}/candidate/",
            "retention-days: 1",
            "if-no-files-found: error",
            "include-hidden-files: false",
        ):
            self.assertIn(line, upload)

    # ---------------------------------------------------------- validate
    def test_validation_matrix_is_exactly_native_amd64_and_arm64(self):
        validate = self.jobs["validate"]
        self.assertEqual(
            re.findall(r"- runner: (\S+)\n\s+arch: (\S+)", validate),
            [("ubuntu-24.04", "amd64"), ("ubuntu-24.04-arm", "arm64")],
        )
        self.assertIn("fail-fast: false", validate)
        self.assertIn("runs-on: ${{ matrix.runner }}", validate)
        for forbidden in ("exclude:", "${{ fromJSON", "fromJson"):
            self.assertNotIn(forbidden, validate)

    def test_validation_reuses_the_harness_with_hard_requirements(self):
        validate = self.jobs["validate"]
        self.assertIn("bash scripts/ci/validate.sh", validate)
        self.assertIn('--arch "$ARCH"', validate)
        self.assertIn("ARCH: ${{ matrix.arch }}", validate)
        self.assertIn("--require-version-bump", validate)
        self.assertIn('--origin "$RUNNER_TEMP/origin/tracker"', validate)
        self.assertNotIn("--arch native", validate)
        self.assertNotIn("--self-test", validate)

    def test_validation_checks_out_the_exact_base_and_verifies_the_artifact(self):
        validate = self.jobs["validate"]
        self.assertIn("ref: ${{ github.sha }}", validate)
        self.assertIn("artifact-ids: ${{ needs.plan.outputs.artifact_id }}", validate)
        self.assertLess(
            validate.find("candidate_cli verify"),
            validate.find("scripts/ci/validate.sh"),
        )
        self.assertIn("--apply", validate)
        for name in (
            "TARGET_REF", "BASE_SHA", "UPSTREAM_VERSION", "UPSTREAM_DIGEST",
            "WRAPPER_VERSION", "DOCKERFILE_SHA256", "CONFIG_SHA256",
            "IDENTITY_SHA256", "RUN_ID",
        ):
            with self.subTest(name=name):
                self.assertIn(f"CANDIDATE_EXPECT_{name}:", validate)

    # ----------------------------------------------------------- publish
    def test_publication_requires_real_dependency_results(self):
        publish = self.jobs["publish"]
        self.assertIn("needs: [plan, validate]", publish)
        self.assertIn("needs.plan.result == 'success'", publish)
        self.assertIn("needs.plan.outputs.state == 'candidate'", publish)
        self.assertIn("needs.validate.result == 'success'", publish)
        self.assertNotIn("always()", publish)
        self.assertNotIn("!cancelled()", publish)
        self.assertIn("NEEDS_JSON: ${{ toJSON(needs) }}", publish)

    def test_publisher_does_not_discover_run_images_or_use_the_discovery_token(self):
        publish = self.jobs["publish"]
        for forbidden in (
            "candidate_cli plan", "update_cli", "audit_cli", "docker ",
            "docker\n", "validate.sh", "WEALTHFOLIO_UPDATER_GITHUB_TOKEN", "github.token",
            "bash scripts/", "git push", "--force", "git commit",
        ):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, publish)
        self.assertIn("candidate_cli publish", publish)
        self.assertIn("--remote origin", publish)
        self.assertIn("ref: ${{ github.sha }}", publish)

    # ----------------------------------------- binding to the invocation
    def test_validate_and_publish_check_out_the_invocation_commit(self):
        for name in ("validate", "publish"):
            with self.subTest(job=name):
                job = self.jobs[name]
                checkout = job.split("actions/checkout@", 1)[1].split("- name:", 1)[0]
                self.assertIn("ref: ${{ github.sha }}", checkout)
                # Executable source is never selected by a plan-provided value.
                self.assertNotIn("needs.plan.outputs", checkout)

    def test_plan_outputs_never_select_the_checkout_or_the_push_target(self):
        for name, job in self.jobs.items():
            for match in re.finditer(r"(?m)^\s+ref: (.*)$", job):
                with self.subTest(job=name, ref=match.group(1)):
                    self.assertNotIn("needs.plan.outputs", match.group(1))
        for body in run_blocks(self.jobs["publish"]):
            self.assertNotIn("needs.", body)

    def test_trusted_context_reaches_validate_and_publish_through_env(self):
        for name in ("validate", "publish"):
            job = self.jobs[name]
            with self.subTest(job=name):
                for line in (
                    "CONTEXT_SHA: ${{ github.sha }}",
                    "CONTEXT_REF: ${{ github.ref_name }}",
                    "CONTEXT_RUN_ID: ${{ github.run_id }}",
                    '--context-sha "$CONTEXT_SHA"',
                    '--context-ref "$CONTEXT_REF"',
                    '--context-run-id "$CONTEXT_RUN_ID"',
                ):
                    self.assertIn(line, job)
        self.assertEqual(self.text.count("${{ github.ref_name }}"), 3)

    # ------------------------------------------------ reporting semantics
    def report(self, **env):
        script = next(run_blocks(self.jobs["report"]))
        defaults = {
            "PLAN_RESULT": "success", "PLAN_STATE": "", "PLAN_REASON": "",
            "VALIDATE_RESULT": "skipped", "PUBLISH_RESULT": "skipped",
            "PUBLISH_OUTCOME": "", "PUBLISH_COMMIT": "",
            "UPSTREAM_VERSION": "", "WRAPPER_VERSION": "",
        }
        with tempfile.NamedTemporaryFile("r", suffix=".md") as summary:
            subprocess.run(
                ["bash", "-c", script],
                env={**os.environ, **defaults, **env, "GITHUB_STEP_SUMMARY": summary.name},
                check=True, capture_output=True,
            )
            return summary.read()

    def verdict(self, **env):
        return re.search(r"\*\*(.*)\*\*", self.report(**env)).group(1)

    def test_report_distinguishes_every_outcome(self):
        cases = {
            "no update": (
                {"PLAN_STATE": "noop", "PLAN_REASON": "no-eligible-release"},
                "NO UPDATE", ("DEFERRED", "FAILED", "PUBLISHED", "validated")),
            "deferred": (
                {"PLAN_STATE": "deferred", "PLAN_REASON": "discovery-deferred"},
                "DEFERRED, NOT validated, NOT published", ("NO UPDATE", "PUBLISHED", "FAILED")),
            "failed discovery": (
                {"PLAN_RESULT": "failure"},
                "FAILED, NOT published: planning ended as 'failure'", ("DEFERRED", "NO UPDATE", "PUBLISHED")),
            "stale before plan": (
                {"PLAN_STATE": "stale"}, "STALE, NOT published", ("PUBLISHED:",)),
            "failed validation": (
                {"PLAN_STATE": "candidate", "VALIDATE_RESULT": "failure"},
                "VALIDATION FAILED, NOT published", ("PUBLISHED ",)),
            "cancelled validation": (
                {"PLAN_STATE": "candidate", "VALIDATE_RESULT": "cancelled"},
                "VALIDATION FAILED, NOT published: validation ended as 'cancelled'", ("PUBLISHED ",)),
            "stale at publication": (
                {"PLAN_STATE": "candidate", "VALIDATE_RESULT": "success",
                 "PUBLISH_RESULT": "success", "PUBLISH_OUTCOME": "stale"},
                "STALE, NOT published", ("PUBLISHED ",)),
            "failed publication": (
                {"PLAN_STATE": "candidate", "VALIDATE_RESULT": "success",
                 "PUBLISH_RESULT": "failure"},
                "FAILED, NOT published: publication ended as 'failure'", ("PUBLISHED ",)),
            "published": (
                {"PLAN_STATE": "candidate", "VALIDATE_RESULT": "success",
                 "PUBLISH_RESULT": "success", "PUBLISH_OUTCOME": "published",
                 "PUBLISH_COMMIT": "a" * 40, "UPSTREAM_VERSION": "3.14.0",
                 "WRAPPER_VERSION": "3.14.0-1"},
                "PUBLISHED 3.14.0 as wrapper 3.14.0-1", ("NOT published",)),
        }
        for label, (env, expected, absent) in cases.items():
            with self.subTest(label):
                verdict = self.verdict(**env)
                self.assertTrue(verdict.startswith(expected), verdict)
                for word in absent:
                    self.assertNotIn(word, verdict)

    def test_deferred_is_never_reported_as_validated_or_updated(self):
        text = self.report(PLAN_STATE="deferred", PLAN_REASON="discovery-deferred")
        self.assertIn("DEFERRED", text)
        self.assertIn("next scheduled run retries", text)
        for forbidden in ("PUBLISHED", "NO UPDATE", "VALIDATION FAILED"):
            self.assertNotIn(forbidden, text)

    def test_only_a_real_publication_claims_publication(self):
        for env in (
            {"PLAN_STATE": "candidate", "VALIDATE_RESULT": "success", "PUBLISH_RESULT": "success", "PUBLISH_OUTCOME": "stale"},
            {"PLAN_STATE": "candidate", "VALIDATE_RESULT": "success", "PUBLISH_RESULT": "failure"},
            {"PLAN_STATE": "candidate", "VALIDATE_RESULT": "success", "PUBLISH_RESULT": "success", "PUBLISH_OUTCOME": ""},
            {"PLAN_STATE": "candidate", "VALIDATE_RESULT": "success", "PUBLISH_RESULT": "skipped"},
            {"PLAN_STATE": "weird"},
        ):
            with self.subTest(env=env):
                self.assertFalse(self.verdict(**env).startswith("PUBLISHED"))

    def test_nothing_hides_a_failure(self):
        self.assertNotIn("continue-on-error", self.text)
        self.assertNotIn("|| true", self.text)
        self.assertNotIn("set +e", self.text)

    # ----------------------------------------------------- injection hygiene
    def test_no_expression_is_interpolated_into_a_shell_script(self):
        for body in run_blocks(self.text):
            with self.subTest(body=body.strip()[:50]):
                self.assertNotIn("${{", body)

    def test_untrusted_ref_name_only_reaches_scripts_through_env(self):
        uses = [l.strip() for l in self.text.splitlines() if "${{ github.ref_name }}" in l]
        self.assertEqual(len(uses), 3)  # plan, validate, publish
        for line in uses:
            self.assertRegex(line, r"^[A-Z_]+: \$\{\{ github\.ref_name \}\}$")

    def test_no_unneeded_privileged_capabilities(self):
        for value in (
            "secrets.", "docker push", "docker login", "ghcr.io/ortega3159",
            "tailscale", "environment:", "sudo ", "git push --force",
            "gh release", "gh api", "packages:",
        ):
            with self.subTest(value=value):
                self.assertNotIn(value, self.text)

    def test_commit_message_and_file_scope_live_in_tested_code(self):
        # The two-file commit is created by candidate.publish_candidate (see
        # test_candidate_pipeline); the YAML must not stage or commit itself.
        for forbidden in ("git add", "git commit", "git diff --name-only"):
            self.assertNotIn(forbidden, self.text)


if __name__ == "__main__":
    unittest.main()
