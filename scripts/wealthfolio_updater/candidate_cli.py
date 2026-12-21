"""Command line for the plan -> validate -> publish pipeline.

Exit codes (a separate namespace from the validation harness):

  0      success (the outcome is in ``state`` / ``outcome``, see below)
  30-35  classified discovery transport failure (see transport.py)
  50     invalid or mismatching candidate, or an unmet publication condition
  52     publication was attempted and failed
  1      any other operational failure

``plan`` state / ``publish`` outcome with exit 0:
  plan:    noop | candidate | deferred | stale
  publish: published | stale
Only ``published`` means an update reached the target ref.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import TextIO

from .audit import AuditError
from .audit_execution import (
    AuditExecutionError,
    execute_repository_audit,
)
from .candidate import (
    CONFIG_PATH,
    DOCKERFILE_PATH,
    CandidateError,
    CandidateIdentity,
    ExpectedCandidate,
    WorkflowContext,
    PublishError,
    _OUTPUT_KEY_RE,
    _OUTPUT_VALUE_RE,
    _sha256,
    apply_candidate,
    publish_candidate,
    remote_tip,
    validate_target,
    verify_candidate,
    write_artifact,
    _read_repository_file,
)
from .git_guard import StaleBaseError
from .github_http import GITHUB_TOKEN_ENV
from .policy import PlanState
from .repository import (
    update_local_build_files,
    validate_repository_state,
)
from .transport import TransportError, failure_exit_code, result_line

EXIT_INVALID_CANDIDATE = 50
EXIT_PUBLISH_FAILED = 52

_AUTH_MODES = ("token", "none")


def write_outputs(path: Path | None, values: Mapping[str, str]) -> None:
    """Append single-line, charset-restricted GitHub step outputs."""
    for key, value in values.items():
        if _OUTPUT_KEY_RE.fullmatch(key) is None:
            raise ValueError(f"invalid output name: {key!r}")
        if _OUTPUT_VALUE_RE.fullmatch(value) is None:
            raise ValueError(f"invalid output value for {key}")
    if path is None:
        return
    with open(path, "a", encoding="ascii") as handle:
        for key, value in values.items():
            handle.write(f"{key}={value}\n")


def _append_summary(path: Path | None, text: str) -> None:
    if path is not None:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(text + "\n")


# ------------------------------------------------------------------ plan ---

def run_plan(
    *,
    repository_root: Path,
    expected_git_sha: str,
    target_ref: str,
    event_name: str,
    run_id: str,
    output_dir: Path,
    environ: Mapping[str, str],
    auth_mode: str = "token",
    remote: str | None = None,
    execute_audit: Callable[..., object] = execute_repository_audit,
    tip_reader: Callable[..., str | None] = remote_tip,
    stderr: TextIO | None = None,
) -> dict[str, str]:
    """Read-only planning. Never commits, pushes or writes in the repo."""
    stderr = stderr or sys.stderr
    validate_target(target_ref, event_name)
    if auth_mode not in _AUTH_MODES:
        raise CandidateError("invalid auth mode")
    if len(expected_git_sha) != 40:
        raise CandidateError("invalid expected base SHA")

    root = repository_root.resolve()
    out = output_dir.resolve()
    if out == root or root in out.parents:
        raise CandidateError("artifact directory must be outside the repository")

    if remote is not None:
        tip = tip_reader(root, remote, target_ref)
        if tip != expected_git_sha:
            return {"state": "stale", "reason": "target-moved-before-plan"}

    effective = dict(environ)
    if auth_mode == "none":
        effective.pop(GITHUB_TOKEN_ENV, None)

    try:
        result = execute_audit(
            repository_root=root,
            expected_git_sha=expected_git_sha,
            environ=effective,
        )
    except TransportError as exc:
        if exc.deferred:
            stderr.write(f"discovery deferred to the next run: {exc}\n")
            return {"state": "deferred", "reason": "discovery-deferred"}
        raise

    if result.plan.state == PlanState.NOOP:
        return {"state": "noop", "reason": "no-eligible-release"}
    if result.plan.state != PlanState.CANDIDATE_AUTO:
        raise CandidateError(
            "update requires CANDIDATE_AUTO plan; "
            f"got {result.plan.state.value}"
        )

    target_upstream = result.plan.target_upstream
    target_wrapper = result.plan.target_wrapper
    if target_upstream is None or target_wrapper is None:
        raise CandidateError("automatic candidate is incomplete")
    if result.oci.version != target_upstream:
        raise CandidateError("audited OCI version differs from the target")
    digest = result.oci.inspection.index_digest

    base_dockerfile = _read_repository_file(root, DOCKERFILE_PATH)
    base_config = _read_repository_file(root, CONFIG_PATH)
    previous = validate_repository_state(
        dockerfile_bytes=base_dockerfile,
        config_bytes=base_config,
        state_bytes=None,
    ).wrapper_version
    dockerfile, config = update_local_build_files(
        dockerfile_bytes=base_dockerfile,
        config_bytes=base_config,
        target_upstream=target_upstream,
        target_wrapper=target_wrapper,
        target_digest=digest,
    )
    if dockerfile == base_dockerfile or config == base_config:
        raise CandidateError("candidate must change both files")

    identity = CandidateIdentity(
        target_ref=target_ref,
        base_sha=expected_git_sha,
        upstream_version=str(target_upstream),
        upstream_digest=digest,
        wrapper_version=str(target_wrapper),
        previous_wrapper_version=str(previous),
        run_id=run_id,
        dockerfile_sha256=_sha256(dockerfile),
        config_sha256=_sha256(config),
    )
    write_artifact(out, identity, dockerfile, config)

    return {
        "state": "candidate",
        "target_ref": identity.target_ref,
        "base_sha": identity.base_sha,
        "upstream_version": identity.upstream_version,
        "upstream_digest": identity.upstream_digest,
        "wrapper_version": identity.wrapper_version,
        "previous_wrapper_version": identity.previous_wrapper_version,
        "dockerfile_sha256": identity.dockerfile_sha256,
        "config_sha256": identity.config_sha256,
        "identity_sha256": identity.identity_sha256(),
        "run_id": identity.run_id,
    }


# ------------------------------------------------------------------ main ---

def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="wealthfolio-candidate")
    sub = parser.add_subparsers(dest="command", required=True)

    def common(p, *, repository=True):
        if repository:
            p.add_argument("--repository-root", required=True, type=Path)
        p.add_argument("--github-output", type=Path)
        p.add_argument("--summary-file", type=Path)

    def context_args(p):
        # github.sha, github.ref_name, github.run_id (via env, never inline)
        p.add_argument("--context-sha", required=True)
        p.add_argument("--context-ref", required=True)
        p.add_argument("--context-run-id", required=True)

    plan = sub.add_parser("plan")
    common(plan)
    plan.add_argument("--expected-git-sha", required=True)
    plan.add_argument("--target-ref", required=True)
    plan.add_argument("--event-name", required=True)
    plan.add_argument("--run-id", required=True)
    plan.add_argument("--output-dir", required=True, type=Path)
    plan.add_argument("--auth-mode", default="token")
    plan.add_argument("--remote")

    verify = sub.add_parser("verify")
    common(verify)
    verify.add_argument("--artifact-dir", required=True, type=Path)
    context_args(verify)
    verify.add_argument("--apply", action="store_true")

    publish = sub.add_parser("publish")
    common(publish)
    publish.add_argument("--artifact-dir", required=True, type=Path)
    publish.add_argument("--event-name", required=True)
    context_args(publish)
    publish.add_argument("--remote", default="origin")
    return parser


_PLAN_MEANING = {
    "noop": "no update available; nothing to validate or publish",
    "deferred": (
        "upstream discovery was postponed; NO candidate was evaluated and "
        "nothing was validated or published; the next scheduled run retries"
    ),
    "stale": "the target moved before planning; nothing was evaluated",
}


def _plan_summary(outputs: Mapping[str, str]) -> str:
    state = outputs["state"]
    if state == "candidate":
        return (
            f"plan: **candidate** {outputs['upstream_version']} "
            f"(wrapper {outputs['wrapper_version']}); validation follows"
        )
    return f"plan: **{state}** - {_PLAN_MEANING[state]}"


def _context(args) -> WorkflowContext:
    return WorkflowContext(
        sha=args.context_sha,
        ref_name=args.context_ref,
        run_id=args.context_run_id,
    )


def run_cli(
    argv: Sequence[str],
    *,
    environ: Mapping[str, str] | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
    **plan_dependencies,
) -> int:
    environ = os.environ if environ is None else environ
    stdout = stdout or sys.stdout
    stderr = stderr or sys.stderr
    args = _parser().parse_args(argv)

    try:
        if args.command == "plan":
            outputs = run_plan(
                repository_root=args.repository_root,
                expected_git_sha=args.expected_git_sha,
                target_ref=args.target_ref,
                event_name=args.event_name,
                run_id=args.run_id,
                output_dir=args.output_dir,
                environ=environ,
                auth_mode=args.auth_mode,
                remote=args.remote,
                stderr=stderr,
                **plan_dependencies,
            )
            write_outputs(args.github_output, outputs)
            stdout.write(f"CANDIDATE_RESULT stage=plan state={outputs['state']}\n")
            _append_summary(args.summary_file, _plan_summary(outputs))
            return 0

        if args.command == "verify":
            expected = ExpectedCandidate.from_environ(environ)
            loaded = verify_candidate(
                args.repository_root,
                args.artifact_dir,
                expected,
                context=_context(args),
            )
            if args.apply:
                apply_candidate(args.repository_root, loaded)
            stdout.write(
                "CANDIDATE_RESULT stage=verify state=verified "
                f"applied={'yes' if args.apply else 'no'}\n"
            )
            return 0

        if args.command == "publish":
            expected = ExpectedCandidate.from_environ(environ)
            try:
                needs = json.loads(environ.get("NEEDS_JSON", ""))
            except ValueError as exc:
                raise CandidateError("NEEDS_JSON is not valid JSON") from exc
            result = publish_candidate(
                root=args.repository_root,
                artifact_dir=args.artifact_dir,
                expected=expected,
                event_name=args.event_name,
                context=_context(args),
                needs=needs,
                remote=args.remote,
            )
            write_outputs(
                args.github_output,
                {
                    "outcome": result.outcome.value,
                    "commit": result.commit or "",
                },
            )
            stdout.write(
                f"CANDIDATE_RESULT stage=publish outcome={result.outcome.value}"
                f" detail=\"{result.detail}\"\n"
            )
            _append_summary(
                args.summary_file,
                f"publish: **{result.outcome.value}** {result.detail}",
            )
            return 0

    except CandidateError as exc:
        stderr.write(f"candidate rejected: {exc}\n")
        return EXIT_INVALID_CANDIDATE
    except PublishError as exc:
        stderr.write(f"publication failed: {exc}\n")
        return EXIT_PUBLISH_FAILED
    except TransportError as exc:
        stderr.write(f"updater plan failed: {exc}\n")
        line = result_line(exc)
        if line is not None:
            stderr.write(line + "\n")
        return failure_exit_code(exc)
    except (
        AuditError,
        AuditExecutionError,
        StaleBaseError,
        OSError,
        ValueError,
    ) as exc:
        stderr.write(f"updater failed: {exc}\n")
        return 1

    raise AssertionError("unreachable: unknown command")  # pragma: no cover


def main(argv: Sequence[str] | None = None) -> int:
    return run_cli(sys.argv[1:] if argv is None else argv)


if __name__ == "__main__":
    raise SystemExit(main())
