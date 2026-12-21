"""Offline tests for the candidate pipeline: planning, identity, artifact
verification and guarded publication.

Everything runs against temporary Git repositories. The "remote" is a local
bare repository: no network, no real remote and no credentials are involved.
"""

import io
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from scripts.wealthfolio_updater import candidate, candidate_cli
from scripts.wealthfolio_updater.candidate import (
    CandidateError,
    CandidateIdentity,
    ExpectedCandidate,
    PublishError,
    PublishOutcome,
    WorkflowContext,
    load_artifact,
    publish_candidate,
    validate_target,
    verify_candidate,
)
from scripts.wealthfolio_updater.github_http import (
    GITHUB_TOKEN_ENV,
    GitHubTransportError,
)
from scripts.wealthfolio_updater.models import SemVer, WrapperVersion
from scripts.wealthfolio_updater.policy import PlanState
from scripts.wealthfolio_updater.transport import FailureKind

REPO = Path(__file__).resolve().parents[3]
OLD_DIGEST = "sha256:" + "1" * 64
NEW_DIGEST = "sha256:" + "2" * 64
RUN_ID = "424242"
GOOD_NEEDS = {
    "plan": {"result": "success", "outputs": {"state": "candidate"}},
    "validate": {"result": "success"},
}


def older_tracker_files() -> dict[str, bytes]:
    """The real tracker files, rewound to a synthetic 3.13.1-1 baseline."""
    dockerfile = (REPO / "tracker/Dockerfile").read_text()
    config = (REPO / "tracker/config.yml").read_text()
    live_digest = next(
        line.split("=", 1)[1]
        for line in dockerfile.splitlines()
        if line.startswith("ARG WEALTHFOLIO_DIGEST=")
    )
    dockerfile = dockerfile.replace("3.14.0", "3.13.1").replace(
        live_digest, OLD_DIGEST
    )
    # Independent of the live wrapper revision (3.14.0-1, -2, ...): only the
    # version line is rewound, so wrapper-only changes never break the fixture.
    config, replaced = re.subn(
        r'(?m)^version: "3\.14\.0-[0-9]+"$', 'version: "3.13.1-1"', config
    )
    assert replaced == 1, "tracker/config.yml no longer has a 3.14.0 version line"
    return {
        "tracker/Dockerfile": dockerfile.encode(),
        "tracker/config.yml": config.encode(),
        "tracker/run.sh": b"#!/bin/sh\nexit 0\n",
    }


def audit_result(
    state=PlanState.CANDIDATE_AUTO, target="3.14.0", digest=NEW_DIGEST
):
    upstream = SemVer.parse(target)
    plan = SimpleNamespace(
        state=state,
        target_upstream=upstream if state != PlanState.NOOP else None,
        target_wrapper=(
            WrapperVersion(upstream, 1) if state != PlanState.NOOP else None
        ),
    )
    oci = SimpleNamespace(
        version=upstream, inspection=SimpleNamespace(index_digest=digest)
    )
    return SimpleNamespace(plan=plan, oci=oci)


class GitFixture(unittest.TestCase):
    """A work clone plus a bare 'remote' holding main and the rehearsal ref."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="cand-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        patcher = mock.patch.dict(
            os.environ,
            {
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_CONFIG_SYSTEM": os.devnull,
                "HOME": str(self.tmp),
            },
        )
        patcher.start()
        self.addCleanup(patcher.stop)

        self.remote = self.tmp / "remote.git"
        self.work = self.tmp / "work"
        self.git(self.tmp, "init", "-q", "--bare", "-b", "main", str(self.remote))
        self.git(self.tmp, "init", "-q", "-b", "main", str(self.work))
        for name, data in older_tracker_files().items():
            path = self.work / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        self.git(self.work, "add", "-A")
        self.commit("base")
        self.base = self.head()
        self.git(self.work, "remote", "add", "origin", str(self.remote))
        self.git(self.work, "push", "-q", "origin", "main")
        self.git(
            self.work, "push", "-q", "origin",
            "main:refs/heads/rehearsal/validated-updates",
        )
        self.git(
            self.work, "push", "-q", "origin", "main:refs/heads/other-branch"
        )

    # -- helpers
    def git(self, cwd, *args):
        result = subprocess.run(
            ["git", "-C", str(cwd), *args],
            capture_output=True,
            text=True,
            check=True,
        )
        return result.stdout.strip()

    def commit(self, message):
        self.git(
            self.work, "-c", "user.name=t", "-c", "user.email=t@t",
            "-c", "commit.gpgsign=false", "commit", "-q", "-m", message,
        )

    def head(self):
        return self.git(self.work, "rev-parse", "HEAD")

    def tip(self, ref):
        return self.git(self.remote, "rev-parse", f"refs/heads/{ref}")

    def plan(self, ref="main", event="schedule", **overrides):
        outputs = candidate_cli.run_plan(
            repository_root=self.work,
            expected_git_sha=self.base,
            target_ref=ref,
            event_name=event,
            run_id=RUN_ID,
            output_dir=self.tmp / "artifact",
            environ={},
            remote=str(self.remote),
            execute_audit=lambda **kw: audit_result(),
            **overrides,
        )
        self.assertEqual(outputs["state"], "candidate")
        return outputs

    def expected(self, outputs, **override):
        names = ExpectedCandidate.__dataclass_fields__
        values = {name: outputs[name] for name in names}
        values.update(override)
        return ExpectedCandidate(**values)

    def context(self, outputs=None, **override):
        values = {
            "sha": self.base,
            "ref_name": outputs["target_ref"] if outputs else "main",
            "run_id": RUN_ID,
        }
        values.update(override)
        return WorkflowContext(**values)

    def publish(self, outputs, **kw):
        args = dict(
            root=self.work,
            artifact_dir=self.tmp / "artifact",
            expected=self.expected(outputs),
            event_name="schedule",
            context=self.context(outputs),
            needs=GOOD_NEEDS,
            remote=str(self.remote),
        )
        args.update(kw)
        return publish_candidate(**args)

    def assert_remote_untouched(self, *refs):
        for ref in refs or ("main", "rehearsal/validated-updates", "other-branch"):
            self.assertEqual(self.tip(ref), self.base, ref)


class PlanningTests(GitFixture):
    def test_no_update_is_a_successful_noop(self):
        called = []
        outputs = candidate_cli.run_plan(
            repository_root=self.work, expected_git_sha=self.base,
            target_ref="main", event_name="schedule", run_id=RUN_ID,
            output_dir=self.tmp / "artifact", environ={},
            remote=str(self.remote),
            execute_audit=lambda **kw: audit_result(PlanState.NOOP),
        )
        self.assertEqual(outputs["state"], "noop")
        self.assertFalse((self.tmp / "artifact").exists())
        self.assertEqual(called, [])

    def test_valid_candidate_is_prepared_without_touching_git(self):
        outputs = self.plan()
        self.assertEqual(outputs["upstream_version"], "3.14.0")
        self.assertEqual(outputs["wrapper_version"], "3.14.0-1")
        self.assertEqual(outputs["previous_wrapper_version"], "3.13.1-1")
        self.assertEqual(outputs["upstream_digest"], NEW_DIGEST)
        self.assertEqual(self.head(), self.base)
        self.assertEqual(self.git(self.work, "status", "--porcelain"), "")
        self.assert_remote_untouched()
        loaded = load_artifact(self.tmp / "artifact")
        self.assertEqual(loaded.identity.identity_sha256(), outputs["identity_sha256"])
        self.assertIn(NEW_DIGEST.encode(), loaded.dockerfile)

    def test_only_the_two_designated_files_differ_from_the_base(self):
        self.plan()
        dockerfile, config = candidate.regenerate_candidate(
            self.work, load_artifact(self.tmp / "artifact").identity
        )
        candidate.apply_candidate(
            self.work, load_artifact(self.tmp / "artifact")
        )
        self.assertEqual(
            self.git(self.work, "diff", "--name-only").splitlines(),
            ["tracker/Dockerfile", "tracker/config.yml"],
        )

    def test_unexpected_extra_modification_is_rejected_when_applying(self):
        self.plan()
        loaded = load_artifact(self.tmp / "artifact")
        (self.work / "tracker/run.sh").write_bytes(b"#!/bin/sh\necho changed\n")
        with self.assertRaisesRegex(CandidateError, "modified file set"):
            candidate.apply_candidate(self.work, loaded)

    def test_untracked_extra_file_is_rejected_when_applying(self):
        self.plan()
        loaded = load_artifact(self.tmp / "artifact")
        (self.work / "stray.txt").write_text("x")
        with self.assertRaises(CandidateError):
            candidate.apply_candidate(self.work, loaded)

    def test_deferred_discovery_is_reported_not_published(self):
        def deferred(**kw):
            error = GitHubTransportError("limited", kind=FailureKind.RATE_LIMITED)
            error.deferred = True
            raise error

        outputs = candidate_cli.run_plan(
            repository_root=self.work, expected_git_sha=self.base,
            target_ref="main", event_name="schedule", run_id=RUN_ID,
            output_dir=self.tmp / "artifact", environ={},
            remote=str(self.remote), execute_audit=deferred,
            stderr=io.StringIO(),
        )
        self.assertEqual(outputs["state"], "deferred")
        self.assertFalse((self.tmp / "artifact").exists())

    def test_failed_discovery_is_an_error_never_a_candidate(self):
        def failed(**kw):
            raise GitHubTransportError("down", kind=FailureKind.TRANSIENT)

        code = candidate_cli.run_cli(
            ["plan", "--repository-root", str(self.work),
             "--expected-git-sha", self.base, "--target-ref", "main",
             "--event-name", "schedule", "--run-id", RUN_ID,
             "--output-dir", str(self.tmp / "artifact")],
            environ={}, stdout=io.StringIO(), stderr=io.StringIO(),
            execute_audit=failed,
        )
        self.assertEqual(code, 30)
        self.assertFalse((self.tmp / "artifact").exists())

    def test_token_reaches_discovery_only_in_token_mode(self):
        seen = []

        def spy(**kw):
            seen.append(dict(kw["environ"]))
            return audit_result(PlanState.NOOP)

        for mode, expect in (("token", True), ("none", False)):
            with self.subTest(mode=mode):
                candidate_cli.run_plan(
                    repository_root=self.work, expected_git_sha=self.base,
                    target_ref="main", event_name="schedule", run_id=RUN_ID,
                    output_dir=self.tmp / "artifact",
                    environ={GITHUB_TOKEN_ENV: "synthetic"}, auth_mode=mode,
                    execute_audit=spy,
                )
                self.assertEqual(GITHUB_TOKEN_ENV in seen[-1], expect)

    def test_non_automatic_plan_states_are_failures(self):
        for state in (
            PlanState.POLICY_BLOCK_MAJOR,
            PlanState.CANDIDATE_REVIEW_REQUIRED,
            PlanState.APPROVAL_MISMATCH,
        ):
            with self.subTest(state=state):
                with self.assertRaises(CandidateError):
                    candidate_cli.run_plan(
                        repository_root=self.work, expected_git_sha=self.base,
                        target_ref="main", event_name="schedule", run_id=RUN_ID,
                        output_dir=self.tmp / "artifact", environ={},
                        execute_audit=lambda **kw: audit_result(state),
                    )

    def test_audited_version_must_match_the_plan_target(self):
        bad = audit_result()
        bad.oci.version = SemVer.parse("3.13.9")
        with self.assertRaises(CandidateError):
            candidate_cli.run_plan(
                repository_root=self.work, expected_git_sha=self.base,
                target_ref="main", event_name="schedule", run_id=RUN_ID,
                output_dir=self.tmp / "artifact", environ={},
                execute_audit=lambda **kw: bad,
            )

    def test_target_that_moved_before_planning_is_stale(self):
        other = self.tmp / "other"
        self.git(self.tmp, "clone", "-q", str(self.remote), str(other))
        (other / "new.txt").write_text("x")
        self.git(other, "add", "-A")
        self.git(other, "-c", "user.name=t", "-c", "user.email=t@t",
                 "-c", "commit.gpgsign=false", "commit", "-q", "-m", "move")
        self.git(other, "push", "-q", "origin", "main")
        audited = []
        outputs = candidate_cli.run_plan(
            repository_root=self.work, expected_git_sha=self.base,
            target_ref="main", event_name="schedule", run_id=RUN_ID,
            output_dir=self.tmp / "artifact", environ={},
            remote=str(self.remote),
            execute_audit=lambda **kw: audited.append(1),
        )
        self.assertEqual(outputs["state"], "stale")
        self.assertEqual(audited, [])

    def test_artifact_directory_cannot_live_inside_the_repository(self):
        with self.assertRaises(CandidateError):
            candidate_cli.run_plan(
                repository_root=self.work, expected_git_sha=self.base,
                target_ref="main", event_name="schedule", run_id=RUN_ID,
                output_dir=self.work / "artifact", environ={},
                execute_audit=lambda **kw: audit_result(),
            )

    def test_invalid_version_progression_is_rejected(self):
        for previous, wrapper in (
            ("3.14.0-1", "3.14.0-1"),   # equal
            ("3.14.0-2", "3.14.0-1"),   # decrease
        ):
            with self.subTest(previous=previous):
                with self.assertRaises(CandidateError):
                    CandidateIdentity(
                        target_ref="main", base_sha="a" * 40,
                        upstream_version="3.14.0", upstream_digest=NEW_DIGEST,
                        wrapper_version=wrapper,
                        previous_wrapper_version=previous, run_id=RUN_ID,
                        dockerfile_sha256="b" * 64, config_sha256="c" * 64,
                    )

    def test_step_outputs_reject_unsafe_values(self):
        for value in ("a\nb", "a b", "x" * 300, "$(id)", "a=b;c"):
            with self.subTest(value=value[:10]):
                with self.assertRaises(ValueError):
                    candidate_cli.write_outputs(None, {"state": value})
        with self.assertRaises(ValueError):
            candidate_cli.write_outputs(None, {"Bad Key": "x"})


class CandidateIdentityTests(GitFixture):
    def setUp(self):
        super().setUp()
        self.outputs = self.plan()
        self.artifact = self.tmp / "artifact"

    def verify(self, **override):
        return verify_candidate(
            self.work, self.artifact,
            self.expected(self.outputs, **override),
            context=self.context(self.outputs),
        )

    def rewrite_metadata(self, **changes):
        data = json.loads((self.artifact / "candidate.json").read_text())
        data.update(changes)
        (self.artifact / "candidate.json").write_text(
            json.dumps(data, sort_keys=True, separators=(",", ":")) + "\n"
        )

    def test_valid_candidate_verifies(self):
        loaded = self.verify()
        self.assertEqual(loaded.identity.base_sha, self.base)

    def test_each_trusted_field_is_enforced(self):
        wrong = {
            "target_ref": "rehearsal/validated-updates",
            "base_sha": "f" * 40,
            "upstream_version": "3.15.0",
            "upstream_digest": "sha256:" + "9" * 64,
            "wrapper_version": "3.15.0-1",
            "dockerfile_sha256": "0" * 64,
            "config_sha256": "0" * 64,
            "identity_sha256": "0" * 64,
            "run_id": "1",
        }
        for field, value in wrong.items():
            with self.subTest(field=field):
                with self.assertRaises(CandidateError):
                    self.verify(**{field: value})

    def test_wrong_current_run_is_rejected(self):
        with self.assertRaises(CandidateError):
            verify_candidate(
                self.work, self.artifact, self.expected(self.outputs),
                context=self.context(self.outputs, run_id="999"),
            )

    def test_checkout_on_a_different_base_is_rejected(self):
        (self.work / "tracker/run.sh").write_bytes(b"#!/bin/sh\necho hi\n")
        self.git(self.work, "add", "-A")
        self.commit("drift")
        with self.assertRaises(CandidateError):
            self.verify()

    def test_modified_digest_or_version_in_metadata_is_rejected(self):
        for change in (
            {"upstream_digest": "sha256:" + "3" * 64},
            {"upstream_version": "3.14.1"},
            {"wrapper_version": "3.14.0-2"},
        ):
            with self.subTest(change=change):
                shutil.rmtree(self.artifact)
                self.plan()
                self.rewrite_metadata(**change)
                with self.assertRaises(CandidateError):
                    self.verify()

    def test_modified_file_contents_are_rejected(self):
        for name in ("tracker/Dockerfile", "tracker/config.yml"):
            with self.subTest(name=name):
                shutil.rmtree(self.artifact)
                self.plan()
                path = self.artifact / name
                path.write_bytes(path.read_bytes() + b"# injected\n")
                with self.assertRaises(CandidateError):
                    self.verify()

    def test_file_and_recorded_hash_both_forged_still_fail_trusted_check(self):
        path = self.artifact / "tracker/Dockerfile"
        forged = path.read_bytes() + b"RUN echo pwned\n"
        path.write_bytes(forged)
        meta = json.loads((self.artifact / "candidate.json").read_text())
        meta["files"]["tracker/Dockerfile"] = candidate._sha256(forged)
        (self.artifact / "candidate.json").write_text(
            json.dumps(meta, sort_keys=True, separators=(",", ":")) + "\n"
        )
        with self.assertRaisesRegex(CandidateError, "trusted plan"):
            self.verify()

    def test_regeneration_mismatch_is_detected_even_if_plan_was_compromised(self):
        # An attacker who controls BOTH the artifact and the expected values
        # still cannot get bytes the approved edit function would not produce.
        path = self.artifact / "tracker/Dockerfile"
        forged = path.read_bytes() + b"RUN echo pwned\n"
        path.write_bytes(forged)
        meta = json.loads((self.artifact / "candidate.json").read_text())
        meta["files"]["tracker/Dockerfile"] = candidate._sha256(forged)
        forged_meta = json.dumps(meta, sort_keys=True, separators=(",", ":")) + "\n"
        (self.artifact / "candidate.json").write_text(forged_meta)
        identity = CandidateIdentity.from_json_bytes(forged_meta.encode())
        compromised = self.expected(
            self.outputs,
            dockerfile_sha256=identity.dockerfile_sha256,
            identity_sha256=identity.identity_sha256(),
        )
        with self.assertRaisesRegex(CandidateError, "regenerated"):
            verify_candidate(
                self.work, self.artifact, compromised,
                context=self.context(self.outputs),
            )

    def test_missing_files_are_rejected(self):
        for name in ("candidate.json", "tracker/Dockerfile", "tracker/config.yml"):
            with self.subTest(name=name):
                shutil.rmtree(self.artifact)
                self.plan()
                (self.artifact / name).unlink()
                with self.assertRaises(CandidateError):
                    self.verify()

    def test_additional_files_and_directories_are_rejected(self):
        extras = ["extra.sh", "tracker/run.sh", "tracker/.hidden", ".tracker/x"]
        for extra in extras:
            with self.subTest(extra=extra):
                shutil.rmtree(self.artifact)
                self.plan()
                path = self.artifact / extra
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("x")
                with self.assertRaises(CandidateError):
                    self.verify()

    def test_symlinks_are_rejected(self):
        for name in ("tracker/Dockerfile", "candidate.json"):
            with self.subTest(name=name):
                shutil.rmtree(self.artifact)
                self.plan()
                target = self.tmp / "real"
                target.write_bytes((self.artifact / name).read_bytes())
                (self.artifact / name).unlink()
                os.symlink(target, self.artifact / name)
                with self.assertRaises(CandidateError):
                    self.verify()

    def test_symlinked_directory_is_rejected(self):
        shutil.rmtree(self.artifact / "tracker")
        real = self.tmp / "realdir"
        real.mkdir()
        os.symlink(real, self.artifact / "tracker")
        with self.assertRaises(CandidateError):
            self.verify()

    def test_executable_and_special_files_are_rejected(self):
        os.chmod(self.artifact / "tracker/Dockerfile", 0o755)
        with self.assertRaisesRegex(CandidateError, "executable"):
            self.verify()
        os.chmod(self.artifact / "tracker/Dockerfile", 0o644)
        (self.artifact / "tracker/config.yml").unlink()
        os.mkfifo(self.artifact / "tracker/config.yml")
        with self.assertRaises(CandidateError):
            self.verify()

    def test_oversized_files_are_rejected(self):
        (self.artifact / "tracker/Dockerfile").write_bytes(
            b"x" * (candidate.MAX_FILE_BYTES + 1)
        )
        with self.assertRaisesRegex(CandidateError, "exceeds"):
            self.verify()

    def test_invalid_metadata_is_rejected(self):
        good = (self.artifact / "candidate.json").read_bytes()
        loaded = json.loads(good)
        cases = {
            "not json": b"not json",
            "duplicate key": good.replace(b'{"base_sha"', b'{"base_sha":"x","base_sha"', 1),
            "unknown key": json.dumps({**loaded, "extra": 1}).encode(),
            "missing key": json.dumps({k: v for k, v in loaded.items() if k != "run_id"}).encode(),
            "wrong schema": json.dumps({**loaded, "schema": 2}).encode(),
            "non-canonical spacing": json.dumps(loaded, indent=2).encode(),
            "non-text value": json.dumps({**loaded, "run_id": 5}).encode(),
            "huge": b" " * (candidate.MAX_METADATA_BYTES + 1),
            "extra file entry": json.dumps({**loaded, "files": {**loaded["files"], "x": "0" * 64}}).encode(),
        }
        for label, data in cases.items():
            with self.subTest(label):
                with self.assertRaises(CandidateError):
                    CandidateIdentity.from_json_bytes(data)

    def test_missing_trusted_values_are_rejected(self):
        with self.assertRaisesRegex(CandidateError, "missing trusted"):
            ExpectedCandidate.from_environ({})


class PublicationSafetyTests(GitFixture):
    def test_successful_publication_to_main(self):
        outputs = self.plan()
        result = self.publish(outputs)
        self.assertEqual(result.outcome, PublishOutcome.PUBLISHED)
        self.assertEqual(self.tip("main"), result.commit)
        self.assertEqual(
            self.git(self.remote, "rev-list", "--parents", "-n", "1", result.commit).split()[1:],
            [self.base],
        )
        self.assertEqual(
            self.git(self.remote, "diff-tree", "--no-commit-id", "--name-only", "-r", result.commit).splitlines(),
            ["tracker/Dockerfile", "tracker/config.yml"],
        )
        self.assertEqual(
            self.git(self.remote, "log", "-1", "--format=%s", result.commit),
            "⬆️ chore(wealthfolio): update upstream release",
        )
        body = self.git(self.remote, "log", "-1", "--format=%b", result.commit)
        self.assertIn("Digest: " + NEW_DIGEST, body)
        self.assertEqual(self.tip("rehearsal/validated-updates"), self.base)
        self.assertEqual(self.tip("other-branch"), self.base)

    def test_rehearsal_publication_never_touches_main(self):
        outputs = self.plan(ref="rehearsal/validated-updates", event="workflow_dispatch")
        result = self.publish(outputs, event_name="workflow_dispatch")
        self.assertEqual(result.outcome, PublishOutcome.PUBLISHED)
        self.assertEqual(self.tip("rehearsal/validated-updates"), result.commit)
        self.assertEqual(self.tip("main"), self.base)

    def test_committed_bytes_equal_the_validated_artifact(self):
        outputs = self.plan()
        loaded = load_artifact(self.tmp / "artifact")
        result = self.publish(outputs)
        for name, data in (
            ("tracker/Dockerfile", loaded.dockerfile),
            ("tracker/config.yml", loaded.config),
        ):
            shown = subprocess.run(
                ["git", "-C", str(self.remote), "show", f"{result.commit}:{name}"],
                capture_output=True, check=True,
            ).stdout
            self.assertEqual(shown, data)

    def test_failed_validation_of_either_architecture_blocks_publication(self):
        outputs = self.plan()
        for result in ("failure", "cancelled", "skipped"):
            with self.subTest(validate=result):
                needs = {**GOOD_NEEDS, "validate": {"result": result}}
                with self.assertRaises(CandidateError):
                    self.publish(outputs, needs=needs)
                self.assert_remote_untouched()
                self.assertEqual(self.git(self.work, "status", "--porcelain"), "")

    def test_missing_or_inconclusive_dependency_results_block_publication(self):
        outputs = self.plan()
        bad_needs = (
            {},
            {"plan": GOOD_NEEDS["plan"]},
            {"validate": GOOD_NEEDS["validate"]},
            {**GOOD_NEEDS, "plan": {"result": "failure", "outputs": {"state": "candidate"}}},
            {**GOOD_NEEDS, "plan": {"result": "success", "outputs": {"state": "noop"}}},
            {**GOOD_NEEDS, "plan": {"result": "success", "outputs": {"state": "deferred"}}},
            {**GOOD_NEEDS, "plan": {"result": "success", "outputs": {}}},
            {**GOOD_NEEDS, "validate": {}},
            {**GOOD_NEEDS, "validate": {"result": "Success"}},
        )
        for needs in bad_needs:
            with self.subTest(needs=json.dumps(needs)[:60]):
                with self.assertRaises(CandidateError):
                    self.publish(outputs, needs=needs)
        self.assert_remote_untouched()

    def test_missing_candidate_blocks_publication(self):
        outputs = self.plan()
        shutil.rmtree(self.tmp / "artifact")
        with self.assertRaises(CandidateError):
            self.publish(outputs)
        self.assert_remote_untouched()

    def test_tampered_candidate_blocks_publication(self):
        outputs = self.plan()
        path = self.tmp / "artifact/tracker/config.yml"
        path.write_bytes(path.read_bytes() + b"# x\n")
        with self.assertRaises(CandidateError):
            self.publish(outputs)
        self.assert_remote_untouched()

    def test_stale_target_is_reported_and_nothing_is_pushed(self):
        outputs = self.plan()
        other = self.tmp / "other"
        self.git(self.tmp, "clone", "-q", str(self.remote), str(other))
        (other / "newer.txt").write_text("x")
        self.git(other, "add", "-A")
        self.git(other, "-c", "user.name=t", "-c", "user.email=t@t",
                 "-c", "commit.gpgsign=false", "commit", "-q", "-m", "newer")
        self.git(other, "push", "-q", "origin", "main")
        moved = self.tip("main")
        result = self.publish(outputs)
        self.assertEqual(result.outcome, PublishOutcome.STALE)
        self.assertIsNone(result.commit)
        self.assertEqual(self.tip("main"), moved)
        self.assertEqual(self.head(), self.base)
        self.assertEqual(self.git(self.work, "status", "--porcelain"), "")

    def test_race_after_the_tip_check_is_rejected_as_stale_never_forced(self):
        outputs = self.plan()
        other = self.tmp / "other"
        self.git(self.tmp, "clone", "-q", str(self.remote), str(other))
        (other / "race.txt").write_text("x")
        self.git(other, "add", "-A")
        self.git(other, "-c", "user.name=t", "-c", "user.email=t@t",
                 "-c", "commit.gpgsign=false", "commit", "-q", "-m", "race")
        self.git(other, "push", "-q", "origin", "main")
        moved = self.tip("main")

        real = candidate.remote_tip
        calls = []

        def lying_first_call(root, remote, ref):
            calls.append(1)
            return self.base if len(calls) == 1 else real(root, remote, ref)

        with mock.patch.object(candidate, "remote_tip", lying_first_call):
            result = self.publish(outputs)
        self.assertEqual(result.outcome, PublishOutcome.STALE)
        self.assertEqual(self.tip("main"), moved)  # never overwritten

    def test_push_failure_without_a_moved_target_is_a_failure(self):
        outputs = self.plan()
        hook = self.remote / "hooks/pre-receive"
        hook.write_text("#!/bin/sh\necho rejected >&2\nexit 1\n")
        hook.chmod(0o755)
        with self.assertRaises(PublishError):
            self.publish(outputs)
        self.assert_remote_untouched()

    def test_publication_never_uses_force(self):
        outputs = self.plan()
        recorded = []
        real = candidate._git

        def spy(root, *args, **kw):
            recorded.append(args)
            return real(root, *args, **kw)

        with mock.patch.object(candidate, "_git", spy):
            self.publish(outputs)
        pushes = [a for a in recorded if a and a[0] == "push"]
        self.assertEqual(len(pushes), 1)
        for token in pushes[0]:
            self.assertNotIn(token, ("--force", "-f", "--force-with-lease", "--mirror", "--delete"))
            self.assertFalse(token.startswith("+"))
        add = [a for a in recorded if a and a[0] == "add"][0]
        self.assertEqual(add, ("add", "--", "tracker/Dockerfile", "tracker/config.yml"))

    def test_invalid_refs_and_events_are_refused(self):
        for ref in (
            "feat/validated-updates", "other-branch", "main ", "Main",
            "refs/heads/main", "rehearsal/validated-updates2",
            "rehearsal/other", "../main", "", "main\n",
        ):
            with self.subTest(ref=ref):
                with self.assertRaises(CandidateError):
                    validate_target(ref, "workflow_dispatch")
        for event in ("push", "pull_request", "pull_request_target", "workflow_run", ""):
            with self.subTest(event=event):
                with self.assertRaises(CandidateError):
                    validate_target("main", event)
        with self.assertRaises(CandidateError):
            validate_target("rehearsal/validated-updates", "schedule")
        self.assertEqual(validate_target("main", "schedule"), "main")
        self.assertEqual(validate_target("main", "workflow_dispatch"), "main")

    def test_publication_to_a_disallowed_ref_is_refused_before_any_git_change(self):
        outputs = self.plan()
        with self.assertRaises(CandidateError):
            self.publish(outputs, expected=self.expected(outputs, target_ref="other-branch"))
        with self.assertRaises(CandidateError):
            self.publish(outputs, event_name="push")
        self.assert_remote_untouched()

    def test_publication_is_refused_from_a_dirty_or_moved_checkout(self):
        outputs = self.plan()
        (self.work / "tracker/run.sh").write_bytes(b"#!/bin/sh\necho dirty\n")
        with self.assertRaises(CandidateError):
            self.publish(outputs)
        self.assert_remote_untouched()

    def test_publisher_does_no_discovery_and_runs_no_artifact_code(self):
        source = Path(candidate.__file__).read_text()
        for forbidden in (
            "github_http", "ghcr_http", "fetch_github", "fetch_ghcr",
            "urllib", "execute_repository_audit", "eval(", "exec(",
            "import_module", "shell=True", "os.system",
        ):
            self.assertNotIn(forbidden, source)

    def test_second_publication_of_the_same_candidate_is_stale(self):
        outputs = self.plan()
        self.assertEqual(self.publish(outputs).outcome, PublishOutcome.PUBLISHED)
        self.git(self.work, "reset", "-q", "--hard", self.base)
        result = self.publish(outputs)
        self.assertEqual(result.outcome, PublishOutcome.STALE)


class WorkflowContextBindingTests(GitFixture):
    """The candidate must belong to THIS invocation, not merely to a plan."""

    def setUp(self):
        super().setUp()
        self.outputs = self.plan()  # planned for main, run 424242, base self.base

    def attempt(self, outputs=None, **ctx):
        outputs = outputs or self.outputs
        return self.publish(outputs, context=self.context(outputs, **ctx))

    def test_matching_context_publishes(self):
        self.assertEqual(self.attempt().outcome, PublishOutcome.PUBLISHED)

    def test_planned_base_must_equal_the_invocation_commit(self):
        with self.assertRaisesRegex(CandidateError, "not this workflow's commit"):
            self.attempt(sha="e" * 40)
        self.assert_remote_untouched()

    def test_planned_run_must_equal_the_invocation_run(self):
        with self.assertRaisesRegex(CandidateError, "not this workflow run"):
            self.attempt(run_id="999999")
        self.assert_remote_untouched()

    def test_main_candidate_cannot_be_published_by_a_rehearsal_invocation(self):
        with self.assertRaisesRegex(CandidateError, "not this workflow's ref"):
            self.publish(
                self.outputs, event_name="workflow_dispatch",
                context=self.context(self.outputs, ref_name="rehearsal/validated-updates"),
            )
        # A scheduled invocation is additionally confined to main.
        with self.assertRaisesRegex(CandidateError, "only target main"):
            self.attempt(ref_name="rehearsal/validated-updates")
        self.assert_remote_untouched()

    def test_rehearsal_candidate_cannot_reach_main(self):
        shutil.rmtree(self.tmp / "artifact")
        rehearsal = self.plan(ref="rehearsal/validated-updates", event="workflow_dispatch")
        # Invoked from main, with plan outputs and artifact both saying "rehearsal".
        with self.assertRaisesRegex(CandidateError, "not this workflow's ref"):
            self.publish(
                rehearsal, event_name="workflow_dispatch",
                context=self.context(rehearsal, ref_name="main"),
            )
        # Even a forged "main" in the plan outputs cannot redirect it:
        forged = self.expected(rehearsal, target_ref="main")
        with self.assertRaises(CandidateError):
            self.publish(
                rehearsal, expected=forged, event_name="workflow_dispatch",
                context=self.context(rehearsal, ref_name="main"),
            )
        self.assert_remote_untouched()

    def test_forged_plan_outputs_cannot_override_the_invocation(self):
        # Outputs claim another allowlisted ref / commit / run: all rejected,
        # even though they would be internally consistent with the artifact.
        for override in (
            {"target_ref": "rehearsal/validated-updates"},
            {"base_sha": "d" * 40},
            {"run_id": "1"},
        ):
            with self.subTest(override=override):
                with self.assertRaises(CandidateError):
                    self.publish(
                        self.outputs,
                        expected=self.expected(self.outputs, **override),
                    )
        self.assert_remote_untouched()

    def test_target_comes_from_the_invocation_not_the_plan(self):
        with self.assertRaises(CandidateError):
            self.publish(
                self.outputs,
                context=self.context(self.outputs, ref_name="other-branch"),
            )

    def test_invalid_context_values_are_rejected(self):
        for bad in (
            {"sha": "abc"}, {"sha": "A" * 40}, {"sha": ""},
            {"ref_name": "other-branch"}, {"ref_name": "main\n"},
            {"ref_name": "refs/heads/main"}, {"run_id": ""},
            {"run_id": "12x"},
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(CandidateError):
                    self.context(self.outputs, **bad)

    def test_validate_stage_binds_to_the_invocation_too(self):
        for ctx in ({"sha": "e" * 40}, {"ref_name": "rehearsal/validated-updates"}, {"run_id": "7"}):
            with self.subTest(ctx=ctx):
                with self.assertRaises(CandidateError):
                    verify_candidate(
                        self.work, self.tmp / "artifact",
                        self.expected(self.outputs),
                        context=self.context(self.outputs, **ctx),
                    )

    def test_head_must_still_equal_the_verified_base(self):
        # Binding the plan to github.sha does not replace the HEAD check.
        (self.work / "tracker/run.sh").write_bytes(b"#!/bin/sh\necho drift\n")
        self.git(self.work, "add", "-A")
        self.commit("drift")
        with self.assertRaisesRegex(CandidateError, "planned on"):
            self.attempt()
        self.assert_remote_untouched()

    def test_cli_rejects_context_mismatches(self):
        env = {
            "CANDIDATE_EXPECT_" + k.upper(): self.outputs[k]
            for k in ExpectedCandidate.__dataclass_fields__
        }
        env["NEEDS_JSON"] = json.dumps(GOOD_NEEDS)
        base = ["publish", "--repository-root", str(self.work),
                "--artifact-dir", str(self.tmp / "artifact"),
                "--event-name", "workflow_dispatch", "--remote", str(self.remote)]
        for label, args in (
            ("rehearsal invocation, main candidate",
             ["--context-sha", self.base, "--context-ref", "rehearsal/validated-updates", "--context-run-id", RUN_ID]),
            ("wrong commit",
             ["--context-sha", "e" * 40, "--context-ref", "main", "--context-run-id", RUN_ID]),
            ("wrong run",
             ["--context-sha", self.base, "--context-ref", "main", "--context-run-id", "5"]),
            ("non-allowlisted ref",
             ["--context-sha", self.base, "--context-ref", "feat/x", "--context-run-id", RUN_ID]),
        ):
            with self.subTest(label):
                out, err = io.StringIO(), io.StringIO()
                code = candidate_cli.run_cli(base + args, environ=env, stdout=out, stderr=err)
                self.assertEqual(code, 50, err.getvalue())
        self.assert_remote_untouched()


class PublicationRaceSemanticsTests(GitFixture):
    """Ordinary concurrent changes are stale outcomes; never forced."""

    def advance_remote(self, ref="main"):
        other = self.tmp / "other"
        if not other.exists():
            self.git(self.tmp, "clone", "-q", str(self.remote), str(other))
        self.git(other, "checkout", "-q", "-B", ref, f"origin/{ref}")
        (other / f"ff-{len(list(other.iterdir()))}.txt").write_text("x")
        self.git(other, "add", "-A")
        self.git(other, "-c", "user.name=t", "-c", "user.email=t@t",
                 "-c", "commit.gpgsign=false", "commit", "-q", "-m", "ff")
        self.git(other, "push", "-q", "origin", f"{ref}:{ref}")
        return self.tip(ref)

    def test_a_fast_forward_before_publication_is_stale(self):
        outputs = self.plan()
        moved = self.advance_remote()
        result = self.publish(outputs)
        self.assertEqual(result.outcome, PublishOutcome.STALE)
        self.assertEqual(self.tip("main"), moved)

    def test_several_fast_forwards_are_still_stale(self):
        outputs = self.plan()
        self.advance_remote()
        moved = self.advance_remote()
        self.assertEqual(self.publish(outputs).outcome, PublishOutcome.STALE)
        self.assertEqual(self.tip("main"), moved)

    def test_a_fast_forward_of_another_branch_does_not_block_publication(self):
        outputs = self.plan()
        self.advance_remote("other-branch")
        self.assertEqual(self.publish(outputs).outcome, PublishOutcome.PUBLISHED)

    def test_deleted_target_before_publication_is_stale_and_not_recreated(self):
        outputs = self.plan()
        self.git(self.remote, "update-ref", "-d", "refs/heads/main")
        result = self.publish(outputs)
        self.assertEqual(result.outcome, PublishOutcome.STALE)
        refs = self.git(self.remote, "for-each-ref", "--format=%(refname)")
        self.assertNotIn("refs/heads/main", refs.splitlines())

    def test_rewritten_history_before_publication_is_stale(self):
        outputs = self.plan()
        other = self.tmp / "other"
        self.git(self.tmp, "clone", "-q", str(self.remote), str(other))
        self.git(other, "checkout", "-q", "--orphan", "rewritten")
        (other / "x.txt").write_text("x")
        self.git(other, "add", "-A")
        self.git(other, "-c", "user.name=t", "-c", "user.email=t@t",
                 "-c", "commit.gpgsign=false", "commit", "-q", "-m", "rewrite")
        self.git(other, "push", "-q", "-f", "origin", "rewritten:main")
        rewritten = self.tip("main")
        self.assertEqual(self.publish(outputs).outcome, PublishOutcome.STALE)
        self.assertEqual(self.tip("main"), rewritten)


class CommandLineTests(GitFixture):
    def run_cli(self, argv, env, **kw):
        out, err = io.StringIO(), io.StringIO()
        code = candidate_cli.run_cli(argv, environ=env, stdout=out, stderr=err, **kw)
        return code, out.getvalue(), err.getvalue()

    def ctx_args(self, ref="main", sha=None, run=RUN_ID):
        return ["--context-sha", sha or self.base,
                "--context-ref", ref, "--context-run-id", run]

    def env_for(self, outputs, **extra):
        env = {
            "CANDIDATE_EXPECT_" + k.upper(): outputs[k]
            for k in ExpectedCandidate.__dataclass_fields__
        }
        env.update(extra)
        return env

    def test_plan_verify_publish_through_the_cli(self):
        gh_out = self.tmp / "gh_output"
        code, out, err = self.run_cli(
            ["plan", "--repository-root", str(self.work),
             "--expected-git-sha", self.base, "--target-ref", "main",
             "--event-name", "schedule", "--run-id", RUN_ID,
             "--output-dir", str(self.tmp / "artifact"),
             "--remote", str(self.remote), "--github-output", str(gh_out)],
            {}, execute_audit=lambda **kw: audit_result(),
        )
        self.assertEqual((code, "state=candidate" in gh_out.read_text()), (0, True))
        outputs = dict(line.split("=", 1) for line in gh_out.read_text().splitlines())
        env = self.env_for(outputs)

        code, out, err = self.run_cli(
            ["verify", "--repository-root", str(self.work),
             "--artifact-dir", str(self.tmp / "artifact"),
             *self.ctx_args(), "--apply"], env)
        self.assertEqual(code, 0, err)
        self.assertEqual(
            self.git(self.work, "diff", "--name-only").splitlines(),
            ["tracker/Dockerfile", "tracker/config.yml"],
        )
        self.git(self.work, "checkout", "-q", "--", ".")

        pub_out = self.tmp / "pub_output"
        code, out, err = self.run_cli(
            ["publish", "--repository-root", str(self.work),
             "--artifact-dir", str(self.tmp / "artifact"),
             "--event-name", "schedule", *self.ctx_args(),
             "--remote", str(self.remote), "--github-output", str(pub_out)],
            {**env, "NEEDS_JSON": json.dumps(GOOD_NEEDS)})
        self.assertEqual(code, 0, err)
        self.assertIn("outcome=published", pub_out.read_text())
        self.assertNotEqual(self.tip("main"), self.base)

    def test_publish_cli_exit_codes_never_report_success_for_a_failure(self):
        outputs = self.plan()
        env = self.env_for(outputs)
        base_args = ["publish", "--repository-root", str(self.work),
                     "--artifact-dir", str(self.tmp / "artifact"),
                     "--event-name", "schedule", *self.ctx_args(),
                     "--remote", str(self.remote)]
        cases = {
            "no needs": ({**env}, 50),
            "bad needs json": ({**env, "NEEDS_JSON": "{"}, 50),
            "failed validate": ({**env, "NEEDS_JSON": json.dumps({**GOOD_NEEDS, "validate": {"result": "failure"}})}, 50),
            "no expected values": ({"NEEDS_JSON": json.dumps(GOOD_NEEDS)}, 50),
        }
        for label, (environ, want) in cases.items():
            with self.subTest(label):
                code, _, err = self.run_cli(base_args, environ)
                self.assertEqual(code, want, err)
        self.assert_remote_untouched()

    def test_exit_code_mapping(self):
        def raising(error):
            def run(**kw):
                raise error
            return run

        base = ["plan", "--repository-root", str(self.work),
                "--expected-git-sha", self.base, "--target-ref", "main",
                "--event-name", "schedule", "--run-id", RUN_ID,
                "--output-dir", str(self.tmp / "artifact")]
        rate = GitHubTransportError("x", kind=FailureKind.RATE_LIMITED)
        cases = (
            (rate, 33),
            (GitHubTransportError("x", kind=FailureKind.MISSING), 31),
            (GitHubTransportError("x"), 1),
            (CandidateError("x"), 50),
            (PublishError("x"), 52),
            (ValueError("x"), 1),
        )
        for error, want in cases:
            with self.subTest(error=type(error).__name__, want=want):
                code, out, err = self.run_cli(base, {}, execute_audit=raising(error))
                self.assertEqual(code, want)
                self.assertNotIn("state=candidate", out)

    def test_unexpected_exceptions_are_never_exit_zero(self):
        def boom(**kw):
            raise KeyError("unexpected")

        with self.assertRaises(KeyError):
            self.run_cli(
                ["plan", "--repository-root", str(self.work),
                 "--expected-git-sha", self.base, "--target-ref", "main",
                 "--event-name", "schedule", "--run-id", RUN_ID,
                 "--output-dir", str(self.tmp / "artifact")],
                {}, execute_audit=boom)


if __name__ == "__main__":
    unittest.main()
