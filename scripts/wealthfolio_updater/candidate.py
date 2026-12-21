"""Candidate identity, artifact verification and guarded publication.

Trust model of the plan -> validate -> publish pipeline
-------------------------------------------------------
* ``plan`` (read-only) prepares the two candidate files and publishes the
  candidate identity through TWO independent channels: the artifact
  (``candidate.json`` + the two files) and the trusted job outputs.
* ``validate`` and ``publish`` never trust the artifact by itself. They
  compare it with the job outputs (``CANDIDATE_EXPECT_*``), and they
  REGENERATE the two files from the checked-out base commit with the same
  approved edit function, byte for byte. The artifact is data: nothing in it
  is ever executed.
* ``publish`` is the only stage with write access. It does no release
  discovery, resolves no digest, and re-checks that the target ref still
  points at the planned base commit immediately before pushing without force.

Binding to the invocation: the plan outputs are not trusted on their own.
``validate`` and ``publish`` check out ``github.sha`` and require the planned
base SHA, target ref and run id to equal ``github.sha``, ``github.ref_name``
and ``github.run_id`` (``WorkflowContext``). The publication target is taken
from the invocation, so a candidate planned for one allowlisted ref can never
be applied by an invocation of another (a rehearsal can never reach ``main``).

Concurrency: a concurrent fast-forward (or any other change) of the target
before publication is a STALE outcome; a push that loses a race is rejected
by Git as non-fast-forward and reported as stale. Force is never used.
Known limit, outside the contract and deliberately not handled with locks:
an administrator who DELETES the target branch, or rewrites its history,
in the instant between the final tip check and the push can make a
non-force push (re)create the branch at base + candidate. Before that
instant both cases are detected and reported as stale (tested).

Source-level identity is guaranteed (the committed files are exactly the
validated bytes). Device-side image identity is NOT: Home Assistant builds
the image locally, and OS packages installed during that build (apk) may
differ from the ones the validation run installed.
"""

from __future__ import annotations

import enum
import hashlib
import json
import os
import re
import stat
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from .audit_execution import (
    AuditExecutionError,
    assert_clean_git_worktree,
    read_git_head,
)
from .models import SemVer, WrapperVersion
from .repository import (
    update_local_build_files,
    validate_repository_state,
)

SCHEMA_VERSION = 1

PRODUCTION_REF = "main"
REHEARSAL_REF = "rehearsal/validated-updates"
ALLOWED_TARGET_REFS = (PRODUCTION_REF, REHEARSAL_REF)
ALLOWED_EVENTS = ("schedule", "workflow_dispatch")

DOCKERFILE_PATH = "tracker/Dockerfile"
CONFIG_PATH = "tracker/config.yml"
METADATA_NAME = "candidate.json"
CANDIDATE_FILES = (DOCKERFILE_PATH, CONFIG_PATH)

MAX_METADATA_BYTES = 8 * 1024
MAX_FILE_BYTES = 64 * 1024

COMMIT_SUBJECT = "⬆️ chore(wealthfolio): update upstream release"
_COMMIT_NAME = "github-actions[bot]"
_COMMIT_EMAIL = (
    "41898282+github-actions[bot]@users.noreply.github.com"
)

_SHA_RE = re.compile(r"[0-9a-f]{40}")
_DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}")
_HASH_RE = re.compile(r"[0-9a-f]{64}")
_RUN_ID_RE = re.compile(r"[0-9]{1,20}")
_OUTPUT_KEY_RE = re.compile(r"[a-z][a-z0-9_]{0,40}")
_OUTPUT_VALUE_RE = re.compile(r"[A-Za-z0-9._:/@+\-]{0,200}")

_EXPECT_ENV_PREFIX = "CANDIDATE_EXPECT_"


class CandidateError(RuntimeError):
    """The candidate or its context is invalid; nothing may be published."""


class PublishError(RuntimeError):
    """Publication was attempted and did not complete."""


class PublishOutcome(str, enum.Enum):
    PUBLISHED = "published"
    STALE = "stale"


@dataclass(frozen=True)
class PublishResult:
    outcome: PublishOutcome
    commit: str | None
    detail: str


# ---------------------------------------------------------------- refs ---

def validate_target(ref: str, event_name: str) -> str:
    """Only exact allowlisted branches; schedules only ever target main."""
    if event_name not in ALLOWED_EVENTS:
        raise CandidateError(f"event {event_name!r} may not publish")
    if ref not in ALLOWED_TARGET_REFS:
        raise CandidateError(f"target ref {ref!r} is not allowlisted")
    if event_name == "schedule" and ref != PRODUCTION_REF:
        raise CandidateError("scheduled runs may only target main")
    return ref


# ------------------------------------------------------------ identity ---

def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _reject_duplicates(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key!r}")
        result[key] = value
    return result


@dataclass(frozen=True)
class CandidateIdentity:
    target_ref: str
    base_sha: str
    upstream_version: str
    upstream_digest: str
    wrapper_version: str
    previous_wrapper_version: str
    run_id: str
    dockerfile_sha256: str
    config_sha256: str

    def __post_init__(self) -> None:
        if self.target_ref not in ALLOWED_TARGET_REFS:
            raise CandidateError("target ref is not allowlisted")
        _require(_SHA_RE, self.base_sha, "base SHA")
        _require(_DIGEST_RE, self.upstream_digest, "upstream digest")
        _require(_RUN_ID_RE, self.run_id, "run id")
        _require(_HASH_RE, self.dockerfile_sha256, "Dockerfile hash")
        _require(_HASH_RE, self.config_sha256, "config hash")
        try:
            upstream = SemVer.parse(self.upstream_version)
            wrapper = WrapperVersion.parse(self.wrapper_version)
            previous = WrapperVersion.parse(
                self.previous_wrapper_version
            )
        except ValueError as exc:
            raise CandidateError(str(exc)) from exc
        for text, parsed, label in (
            (self.upstream_version, upstream, "upstream version"),
            (self.wrapper_version, wrapper, "wrapper version"),
            (
                self.previous_wrapper_version,
                previous,
                "previous wrapper version",
            ),
        ):
            if str(parsed) != text:
                raise CandidateError(f"{label} is not canonical")
        if wrapper.upstream != upstream:
            raise CandidateError(
                "wrapper version does not belong to the upstream version"
            )
        if not wrapper > previous:
            raise CandidateError(
                "wrapper version must increase "
                f"({self.previous_wrapper_version} -> "
                f"{self.wrapper_version})"
            )

    def to_dict(self) -> dict:
        return {
            "schema": SCHEMA_VERSION,
            "target_ref": self.target_ref,
            "base_sha": self.base_sha,
            "upstream_version": self.upstream_version,
            "upstream_digest": self.upstream_digest,
            "wrapper_version": self.wrapper_version,
            "previous_wrapper_version": self.previous_wrapper_version,
            "run_id": self.run_id,
            "files": {
                DOCKERFILE_PATH: self.dockerfile_sha256,
                CONFIG_PATH: self.config_sha256,
            },
        }

    def to_json_bytes(self) -> bytes:
        return (
            json.dumps(
                self.to_dict(),
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=True,
            )
            + "\n"
        ).encode("ascii")

    def identity_sha256(self) -> str:
        return _sha256(self.to_json_bytes())

    @classmethod
    def from_json_bytes(cls, data: bytes) -> "CandidateIdentity":
        if len(data) > MAX_METADATA_BYTES:
            raise CandidateError("candidate metadata is too large")
        try:
            raw = json.loads(
                data.decode("utf-8"),
                object_pairs_hook=_reject_duplicates,
            )
        except (UnicodeDecodeError, ValueError) as exc:
            raise CandidateError(
                f"candidate metadata is not valid JSON: {exc}"
            ) from exc

        expected_keys = {
            "schema",
            "target_ref",
            "base_sha",
            "upstream_version",
            "upstream_digest",
            "wrapper_version",
            "previous_wrapper_version",
            "run_id",
            "files",
        }
        if not isinstance(raw, dict) or set(raw) != expected_keys:
            raise CandidateError(
                "candidate metadata has missing or unexpected keys"
            )
        if raw["schema"] != SCHEMA_VERSION or type(raw["schema"]) is not int:
            raise CandidateError("unsupported candidate schema")
        files = raw["files"]
        if not isinstance(files, dict) or set(files) != set(CANDIDATE_FILES):
            raise CandidateError(
                "candidate metadata must list exactly the two files"
            )
        strings = {
            key: raw[key]
            for key in expected_keys - {"schema", "files"}
        }
        if any(type(value) is not str for value in strings.values()):
            raise CandidateError("candidate metadata values must be text")
        if any(type(v) is not str for v in files.values()):
            raise CandidateError("candidate file hashes must be text")

        identity = cls(
            dockerfile_sha256=files[DOCKERFILE_PATH],
            config_sha256=files[CONFIG_PATH],
            **strings,
        )
        if identity.to_json_bytes() != data:
            raise CandidateError(
                "candidate metadata is not in canonical form"
            )
        return identity


def _require(pattern: re.Pattern, value: object, label: str) -> None:
    if type(value) is not str or pattern.fullmatch(value) is None:
        raise CandidateError(f"invalid {label}")


# ------------------------------------------------- trusted expectation ---

@dataclass(frozen=True)
class ExpectedCandidate:
    """Values taken from the trusted plan-job outputs, not the artifact."""

    target_ref: str
    base_sha: str
    upstream_version: str
    upstream_digest: str
    wrapper_version: str
    dockerfile_sha256: str
    config_sha256: str
    identity_sha256: str
    run_id: str

    @classmethod
    def from_environ(cls, environ: Mapping[str, str]) -> "ExpectedCandidate":
        values = {}
        missing = []
        for field in cls.__dataclass_fields__:
            name = _EXPECT_ENV_PREFIX + field.upper()
            value = environ.get(name)
            if not value:
                missing.append(name)
            else:
                values[field] = value
        if missing:
            raise CandidateError(
                "missing trusted candidate values: " + ", ".join(missing)
            )
        return cls(**values)


def verify_identity(
    identity: CandidateIdentity,
    expected: ExpectedCandidate,
) -> None:
    pairs = (
        ("target ref", identity.target_ref, expected.target_ref),
        ("base SHA", identity.base_sha, expected.base_sha),
        ("upstream version", identity.upstream_version, expected.upstream_version),
        ("upstream digest", identity.upstream_digest, expected.upstream_digest),
        ("wrapper version", identity.wrapper_version, expected.wrapper_version),
        ("Dockerfile hash", identity.dockerfile_sha256, expected.dockerfile_sha256),
        ("config hash", identity.config_sha256, expected.config_sha256),
        ("run id", identity.run_id, expected.run_id),
        ("identity hash", identity.identity_sha256(), expected.identity_sha256),
    )
    for label, actual, wanted in pairs:
        if actual != wanted:
            raise CandidateError(
                f"candidate {label} does not match the trusted plan"
            )


# ----------------------------------------------- workflow-context binding ---

@dataclass(frozen=True)
class WorkflowContext:
    """The invocation itself, from trusted workflow context values.

    ``sha`` is ``github.sha``, ``ref_name`` is ``github.ref_name`` and
    ``run_id`` is ``github.run_id``. A candidate is only ever valid for the
    invocation that planned it: the plan outputs alone are not enough, because
    a candidate for one allowlisted ref must never be applied by another.
    """

    sha: str
    ref_name: str
    run_id: str

    def __post_init__(self) -> None:
        _require(_SHA_RE, self.sha, "workflow commit SHA")
        _require(_RUN_ID_RE, self.run_id, "workflow run id")
        if self.ref_name not in ALLOWED_TARGET_REFS:
            raise CandidateError("workflow ref is not allowlisted")


def bind_to_context(
    identity: CandidateIdentity,
    expected: ExpectedCandidate,
    context: WorkflowContext,
) -> None:
    """Planned identity AND trusted plan outputs must equal this invocation."""
    for label, planned in (
        ("base SHA", identity.base_sha),
        ("expected base SHA", expected.base_sha),
    ):
        if planned != context.sha:
            raise CandidateError(
                f"candidate {label} is not this workflow's commit"
            )
    for label, planned in (
        ("target ref", identity.target_ref),
        ("expected target ref", expected.target_ref),
    ):
        if planned != context.ref_name:
            raise CandidateError(
                f"candidate {label} is not this workflow's ref"
            )
    for label, planned in (
        ("run id", identity.run_id),
        ("expected run id", expected.run_id),
    ):
        if planned != context.run_id:
            raise CandidateError(
                f"candidate {label} is not this workflow run"
            )


# ------------------------------------------------------------ artifact ---

@dataclass(frozen=True)
class LoadedCandidate:
    identity: CandidateIdentity
    dockerfile: bytes
    config: bytes


def write_artifact(
    directory: Path,
    identity: CandidateIdentity,
    dockerfile: bytes,
    config: bytes,
) -> None:
    if directory.exists() and any(directory.iterdir()):
        raise CandidateError("artifact directory must be empty")
    if (
        _sha256(dockerfile) != identity.dockerfile_sha256
        or _sha256(config) != identity.config_sha256
    ):
        raise CandidateError("identity does not describe the files")
    (directory / "tracker").mkdir(parents=True, exist_ok=True)
    for relative, data in (
        (METADATA_NAME, identity.to_json_bytes()),
        (DOCKERFILE_PATH, dockerfile),
        (CONFIG_PATH, config),
    ):
        path = directory / relative
        path.write_bytes(data)
        path.chmod(0o644)


def _read_regular(path: Path, limit: int, label: str) -> bytes:
    try:
        # O_NONBLOCK: a FIFO must fail the regular-file check, never hang.
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        raise CandidateError(f"cannot open {label}: {exc.strerror}") from exc
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise CandidateError(f"{label} is not a regular file")
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise CandidateError(f"{label} exceeds {limit} bytes")
    return data


def load_artifact(directory: Path) -> LoadedCandidate:
    """Strictly load a downloaded artifact; never executes anything."""
    try:
        root_info = os.lstat(directory)
    except OSError as exc:
        raise CandidateError("candidate artifact is missing") from exc
    if not stat.S_ISDIR(root_info.st_mode):
        raise CandidateError("candidate artifact is not a directory")

    found_files: set[str] = set()
    for current, dirnames, filenames in os.walk(directory, followlinks=False):
        relative_dir = Path(current).relative_to(directory).as_posix()
        for name in dirnames:
            entry = (
                name if relative_dir == "." else f"{relative_dir}/{name}"
            )
            info = os.lstat(Path(current) / name)
            if stat.S_ISLNK(info.st_mode) or entry != "tracker":
                raise CandidateError(
                    f"unexpected directory in artifact: {entry}"
                )
        for name in filenames:
            relative = (
                name if relative_dir == "." else f"{relative_dir}/{name}"
            )
            info = os.lstat(Path(current) / name)
            if not stat.S_ISREG(info.st_mode):
                raise CandidateError(
                    f"artifact entry is not a regular file: {relative}"
                )
            if info.st_mode & 0o111:
                raise CandidateError(
                    f"artifact file must not be executable: {relative}"
                )
            found_files.add(relative)

    allowed = {METADATA_NAME, *CANDIDATE_FILES}
    if found_files != allowed:
        extra = sorted(found_files - allowed)
        missing = sorted(allowed - found_files)
        raise CandidateError(
            "artifact file set is not exact "
            f"(missing={missing}, unexpected={extra})"
        )

    identity = CandidateIdentity.from_json_bytes(
        _read_regular(
            directory / METADATA_NAME, MAX_METADATA_BYTES, METADATA_NAME
        )
    )
    dockerfile = _read_regular(
        directory / DOCKERFILE_PATH, MAX_FILE_BYTES, DOCKERFILE_PATH
    )
    config = _read_regular(
        directory / CONFIG_PATH, MAX_FILE_BYTES, CONFIG_PATH
    )
    if _sha256(dockerfile) != identity.dockerfile_sha256:
        raise CandidateError("Dockerfile does not match its recorded hash")
    if _sha256(config) != identity.config_sha256:
        raise CandidateError("config.yml does not match its recorded hash")
    return LoadedCandidate(identity, dockerfile, config)


# ------------------------------------------------ base-tree regeneration ---

def _read_repository_file(root: Path, relative: str) -> bytes:
    path = root / relative
    parent = path.parent
    for candidate in (parent, path):
        info = os.lstat(candidate)
        if stat.S_ISLNK(info.st_mode):
            raise CandidateError(f"{relative} must not be a symlink")
    return _read_regular(path, MAX_FILE_BYTES, relative)


def regenerate_candidate(
    root: Path,
    identity: CandidateIdentity,
) -> tuple[bytes, bytes]:
    """Re-derive the two files from the base tree, without any network."""
    try:
        head = read_git_head(root)
        assert_clean_git_worktree(root)
    except AuditExecutionError as exc:
        raise CandidateError(str(exc)) from exc
    if head != identity.base_sha:
        raise CandidateError(
            f"checkout is {head}, candidate was planned on "
            f"{identity.base_sha}"
        )

    base_dockerfile = _read_repository_file(root, DOCKERFILE_PATH)
    base_config = _read_repository_file(root, CONFIG_PATH)
    try:
        repository = validate_repository_state(
            dockerfile_bytes=base_dockerfile,
            config_bytes=base_config,
            state_bytes=None,
        )
        if str(repository.wrapper_version) != identity.previous_wrapper_version:
            raise CandidateError(
                "base wrapper version differs from the planned one"
            )
        dockerfile, config = update_local_build_files(
            dockerfile_bytes=base_dockerfile,
            config_bytes=base_config,
            target_upstream=SemVer.parse(identity.upstream_version),
            target_wrapper=WrapperVersion.parse(identity.wrapper_version),
            target_digest=identity.upstream_digest,
        )
    except ValueError as exc:
        raise CandidateError(f"candidate cannot be derived: {exc}") from exc

    if dockerfile == base_dockerfile or config == base_config:
        raise CandidateError("candidate must change both files")
    return dockerfile, config


def verify_candidate(
    root: Path,
    artifact_dir: Path,
    expected: ExpectedCandidate,
    *,
    context: WorkflowContext,
) -> LoadedCandidate:
    """Artifact == trusted plan == this invocation == regenerated bytes."""
    loaded = load_artifact(artifact_dir)
    verify_identity(loaded.identity, expected)
    bind_to_context(loaded.identity, expected, context)
    dockerfile, config = regenerate_candidate(root, loaded.identity)
    if dockerfile != loaded.dockerfile or config != loaded.config:
        raise CandidateError(
            "artifact differs from the regenerated candidate"
        )
    return loaded


def apply_candidate(root: Path, loaded: LoadedCandidate) -> None:
    """Write the two verified files; any other change is an error."""
    (root / DOCKERFILE_PATH).write_bytes(loaded.dockerfile)
    (root / CONFIG_PATH).write_bytes(loaded.config)
    changed = changed_files(root)
    if changed != set(CANDIDATE_FILES):
        raise CandidateError(
            f"unexpected modified file set: {sorted(changed)}"
        )


# ----------------------------------------------------------------- git ---

def _git(
    root: Path,
    *args: str,
    check: bool = True,
    timeout: int = 120,
) -> subprocess.CompletedProcess:
    env = {
        **os.environ,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    result = subprocess.run(
        ["git", "-C", str(root), *args],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=timeout,
        check=False,
        shell=False,
        env=env,
    )
    if check and result.returncode != 0:
        raise PublishError(
            f"git {args[0]} failed (exit {result.returncode})"
        )
    return result


def changed_files(root: Path) -> set[str]:
    result = _git(
        root, "status", "--porcelain=v1", "--untracked-files=all"
    )
    changed = set()
    for line in result.stdout.decode("utf-8", "replace").splitlines():
        if len(line) < 4 or line[:3] != " M ":
            raise CandidateError(f"unexpected worktree entry: {line!r}")
        changed.add(line[3:])
    return changed


def remote_tip(root: Path, remote: str, ref: str) -> str | None:
    """Current SHA of refs/heads/<ref> on the remote (None if absent)."""
    if not remote or remote.startswith("-"):
        raise CandidateError("invalid remote")
    if ref not in ALLOWED_TARGET_REFS:
        raise CandidateError("target ref is not allowlisted")
    result = _git(
        root,
        "ls-remote",
        "--refs",
        remote,
        f"refs/heads/{ref}",
        check=False,
    )
    if result.returncode != 0:
        raise CandidateError("cannot read the remote target ref")
    lines = result.stdout.decode("ascii", "replace").splitlines()
    tips = [
        line.split("\t", 1)[0]
        for line in lines
        if line.endswith(f"\trefs/heads/{ref}")
    ]
    if not tips:
        return None
    if len(tips) != 1 or _SHA_RE.fullmatch(tips[0]) is None:
        raise CandidateError("ambiguous remote target ref")
    return tips[0]


def check_needs(needs: Mapping[str, object]) -> None:
    """Gate on the real dependency results, not on a green conclusion."""
    try:
        plan = needs["plan"]
        validate = needs["validate"]
        if (
            plan["result"] != "success"
            or plan["outputs"]["state"] != "candidate"
            or validate["result"] != "success"
        ):
            raise CandidateError(
                "publication requires a successful plan with a candidate "
                "and successful validation of every architecture"
            )
    except (KeyError, TypeError) as exc:
        raise CandidateError("dependency results are incomplete") from exc


def publish_candidate(
    *,
    root: Path,
    artifact_dir: Path,
    expected: ExpectedCandidate,
    event_name: str,
    context: WorkflowContext,
    needs: Mapping[str, object],
    remote: str = "origin",
) -> PublishResult:
    """Verify everything again, then commit and push WITHOUT force."""
    # The ref comes from the invocation, never from the plan outputs.
    validate_target(context.ref_name, event_name)
    check_needs(needs)
    loaded = verify_candidate(
        root, artifact_dir, expected, context=context
    )
    identity = loaded.identity
    ref = identity.target_ref

    tip = remote_tip(root, remote, ref)
    if tip != identity.base_sha:
        return PublishResult(
            PublishOutcome.STALE,
            None,
            f"{ref} moved from {identity.base_sha} to {tip}",
        )

    apply_candidate(root, loaded)
    _git(root, "add", "--", *CANDIDATE_FILES)
    body = (
        f"Upstream: {identity.upstream_version}\n"
        f"Digest: {identity.upstream_digest}\n"
        f"Wrapper: {identity.previous_wrapper_version} -> "
        f"{identity.wrapper_version}\n"
        f"Validated: native amd64 and arm64, workflow run "
        f"{identity.run_id}\n"
        f"Candidate: {identity.identity_sha256()}"
    )
    _git(
        root,
        "-c", f"user.name={_COMMIT_NAME}",
        "-c", f"user.email={_COMMIT_EMAIL}",
        "-c", "commit.gpgsign=false",
        "-c", "core.hooksPath=/dev/null",
        "commit", "--no-verify", "-m", COMMIT_SUBJECT, "-m", body,
    )
    commit = _git(root, "rev-parse", "--verify", "HEAD").stdout.decode().strip()

    parents = _git(root, "rev-list", "--parents", "-n", "1", commit).stdout.decode().split()
    touched = set(
        _git(root, "diff-tree", "--no-commit-id", "--name-only", "-r", commit)
        .stdout.decode()
        .split()
    )
    if parents[1:] != [identity.base_sha] or touched != set(CANDIDATE_FILES):
        raise PublishError("created commit does not match the candidate")

    push = _git(
        root,
        "push",
        "--porcelain",
        remote,
        f"{commit}:refs/heads/{ref}",
        check=False,
    )
    if push.returncode != 0:
        # Never retry or force: re-read the ref to say what happened.
        now = remote_tip(root, remote, ref)
        if now != identity.base_sha:
            return PublishResult(
                PublishOutcome.STALE,
                None,
                f"push rejected; {ref} is now {now}",
            )
        raise PublishError("push failed although the target did not move")

    confirmed = remote_tip(root, remote, ref)
    if confirmed != commit:
        raise PublishError("could not confirm the published commit")
    return PublishResult(PublishOutcome.PUBLISHED, commit, "published")
