# Wealthfolio updater

Maintainer documentation for the automation that keeps this repository's
Wealthfolio wrapper (`tracker/`) current with upstream releases. User
documentation is in [`tracker/DOCS.md`](../../tracker/DOCS.md); the checks
that validate a candidate are in [`scripts/ci/README.md`](../ci/README.md).

## What it does and does not do

- Looks for the newest **stable** upstream Wealthfolio release.
- Builds an exact candidate: the two files that carry the upstream version.
- Validates the candidate on native `amd64` and `arm64` runners.
- Commits exactly those two files to the target branch, **only** if every
  check passed and the branch has not moved.
- Never installs anything into Home Assistant, never publishes a container
  image or package (Home Assistant builds locally from `tracker/`), never
  opens issues, and keeps no state between runs. It does not edit
  `tracker/CHANGELOG.md`.

## Pipeline

```text
plan (read-only)  ->  validate (read-only, amd64 + arm64)  ->  publish (write)  ->  report
```

Workflow: [`.github/workflows/wealthfolio-updater-audit.yml`](../../.github/workflows/wealthfolio-updater-audit.yml)
(the file name is historical). Code: `candidate.py` (identity, artifact,
verification, publication) and `candidate_cli.py` (`plan`, `verify`,
`publish` subcommands).

| Stage | Permissions | What it does |
|---|---|---|
| `plan` | `contents: read` | Runs the offline unit tests, discovers the upstream release, validates the upstream image, writes the candidate files to a directory **outside** the repository, and exposes the candidate identity as job outputs. It never commits or pushes. |
| `validate` (matrix) | `contents: read` | Checks out `github.sha`, downloads the candidate artifact, verifies it, writes the two files, and runs `scripts/ci/validate.sh --arch amd64|arm64 --require-version-bump`. No `--self-test` or `--regression`. |
| `publish` | `contents: write` (the only job) | Re-verifies everything, regenerates the files itself, re-reads the target branch, commits and pushes without force. |
| `report` | none | Always runs; prints one verdict (see [Outcomes](#outcomes)). |

Python `3.14.2` is used in every job. All third-party actions are pinned to
full commit SHAs.

## Release selection

Discovery reads the upstream GitHub releases (`wealthfolio/wealthfolio`) and
keeps only **stable** releases whose tag is exactly `vX.Y.Z`. Drafts,
pre-releases and non-canonical tags are ignored; a duplicate version fails
the run.

Policy: **the highest stable version that is newer than the pinned one is the
candidate**, whether it is a patch, minor or major step . There is no approval input and no major-version block. If
nothing is newer the plan is `NOOP`. A `NOOP` still checks that the repository
pin matches upstream's real digest for the current version.

Only the plan state `CANDIDATE_AUTO` can proceed. Any other state is a plan
failure (see [Troubleshooting](#troubleshooting)).

## Upstream image verification

For the selected version the plan fetches the GHCR manifest anonymously
(pull-only token, fixed hosts, no redirects) and requires:

- the raw OCI index bytes to hash to the digest being pinned;
- runtime manifests for exactly `linux/amd64` and `linux/arm64`, each once.
  Annotated `attestation-manifest` descriptors (`unknown/unknown`, as BuildKit
  emits them) are tolerated and must reference a valid digest; any other
  platform or unannotated descriptor fails closed;
- the resolved version to equal the candidate version.

The pinned digest goes into `tracker/Dockerfile` as `ARG WEALTHFOLIO_DIGEST`.
The build uses version and digest together, so a moving tag cannot change what
is built.

## Repository contract

`validate_repository_state` runs before any edit and requires, among other
things: one `WEALTHFOLIO_VERSION` and one `WEALTHFOLIO_DIGEST` ARG
(`sha256:` plus 64 lowercase hex digits), one upstream `FROM` using both, the
wrapper version's upstream part equal to the Dockerfile's, the architecture
list exactly `amd64` and `aarch64`, and no `image:` key.

Distribution is `LOCAL_BUILD`: no image is published. The updater edits only:

- `tracker/Dockerfile`: the two ARG values;
- `tracker/config.yml`: the `version:` line.

**Wrapper versions** are `<upstream>-<revision>` with a positive integer
revision. An upstream change resets the revision to `1`. A candidate must be
strictly newer than the current wrapper version; this is also enforced by
`validate.sh --require-version-bump` when tracked wrapper files change.
Wrapper-only changes (new revision, same upstream) are made by hand and are
not produced by this updater.

Edits are **byte exact**: each anchor must match exactly once, the line-ending
convention is preserved, and unrelated bytes are untouched. The tracker files
are LF (`.gitattributes`: `tracker/** text eol=lf`), and the harness rejects CR
characters.

## Candidate identity and artifact

The identity (canonical JSON, strict schema 1) contains: `target_ref`,
`base_sha`, `upstream_version`, `upstream_digest`, `wrapper_version`,
`previous_wrapper_version`, `run_id`, and the SHA-256 of both files. Its own
SHA-256 is `identity_sha256`.

The plan publishes the identity as **job outputs** (a channel separate from the
artifact) and uploads the artifact `wealthfolio-candidate-<run_id>` with
retention of one day:

```text
candidate.json
tracker/Dockerfile
tracker/config.yml
```

The loader accepts only exactly this tree: regular files, no executable bit,
no symlinks, no extra or hidden entries or directories, metadata of at most
8 KiB, each file at most 64 KiB, strict JSON (no duplicate or unknown keys,
canonical form). Hashes next to the artifact prove nothing on their own, so
the expected values always come from the trusted plan outputs.

## Verification and publication

`validate` and `publish` check out **`github.sha`** (never a plan-provided
value) and verify, in order:

1. The artifact matches the strict format and its own hashes.
2. Every identity field equals the trusted plan output (via
   `CANDIDATE_EXPECT_*` environment variables).
3. **Binding to the invocation:** the planned base SHA, target ref and run id
   equal `github.sha`, `github.ref_name` and `github.run_id`. A candidate for
   one allowlisted ref can never be applied by an invocation of another, and
   a rehearsal run can never publish to `main`.
4. `HEAD` equals the planned base and the worktree is clean.
5. **Byte-exact regeneration:** the two files are regenerated from the base
   tree with the same trusted edit function and must equal the artifact bytes.

`publish` additionally requires, from the real `needs` context (not a green
conclusion): plan result `success`, plan state `candidate`, and validate result
`success` exactly. A failed, cancelled or skipped validation never publishes.
It then re-reads the remote tip with `git ls-remote`; if it differs from the
base the outcome is `stale`. Otherwise it writes the two files, stages exactly
those paths, commits (`⬆️ chore(wealthfolio): update upstream release`, with
upstream version, digest, wrapper version, validated run and candidate hash in
the body), verifies the commit (parent is the base, only the two files), and
pushes **without force** to `refs/heads/<ref>`. The publish job does not run
upstream images, discover releases, resolve digests or execute anything from
the artifact; its module imports no network code.

Source-level identity is guaranteed: the committed bytes are the validated
bytes. The image Home Assistant builds on a device may still differ because
OS packages are installed at build time.

### Stale base and the remaining race

A moved target before planning (`plan`) or before the push (`publish`) is
`stale`, never an update. A push that loses a race is rejected as
non-fast-forward and reported `stale` if the branch moved, or as a failure if
it did not. Nothing is retried, rebased, merged or forced.

Known limit, outside the contract and deliberately without locks: an
administrator who **deletes** the target branch or **rewrites its history**
in the instant between the final tip check and the push can make a non-force
push recreate the branch at base plus candidate. Before that instant both
cases are detected and reported as stale.

## Triggers, targets and rehearsal

- Triggers: `schedule` (`37 */6 * * *`) and `workflow_dispatch`. There is no
  `push`, `pull_request` or `pull_request_target` trigger. Scheduled runs
  execute from the default branch, so they target `main`.
- Allowed target refs, enforced twice (job `if` and code): `main` and
  `rehearsal/validated-updates`. A scheduled run may only target `main`. Any
  other ref skips every job.
- **Rehearsal:** a manual dispatch on `rehearsal/validated-updates` runs the
  whole pipeline and may publish only to that branch. To rehearse
  meaningfully the branch must start from a commit whose tracker files are a
  real earlier published wrapper (real older version and digest), because
  `main` normally already has the latest release. Never use invented values.
- Concurrency group `wealthfolio-updater-<ref>` with
  `cancel-in-progress: false`: runs on one ref queue and an in-flight
  publication is never cancelled. Staleness, not cancellation, is how
  overlapping runs are resolved.
- The workflow default is `contents: read`; only `publish` has write access and
  the only credential-persisting checkout.

## Authentication, transport and retries

`WEALTHFOLIO_UPDATER_GITHUB_TOKEN` (set from `github.token`, **plan step
only**) authenticates the GitHub releases request to raise the rate limit. It
is treated as an **opaque** credential: no prefix, length or structure is
assumed, only that it is safe in an HTTP header (visible ASCII, at most 8192
characters). It is sent only to `https://api.github.com`, redirects are
refused, it is never sent to GHCR, never logged and never written to an
artifact.

Repository variable `WEALTHFOLIO_UPDATER_AUTH` selects the mode: `token`
(default) or `none` (anonymous). A rejected token fails with kind `auth` and
is **never** silently downgraded to anonymous access. Whether `github.token`
may read the upstream organization's public releases is not covered by GitHub's
documentation; the owner's rehearsal ran in the default `token` mode and
discovery succeeded. If that ever stops working, set the variable to `none`.

Failures are classified once (`transport.py`) and retried at most three times
per request with 2 s and 5 s back-off, sharing one 60 s waiting budget per run:

| Kind | Meaning | Exit |
|---|---|---|
| `transient` | network, timeout, HTTP 408/500/502/503/504 (retried) | 30 |
| `missing` | HTTP 404/410 | 31 |
| `auth` | HTTP 401 | 32 |
| `rate_limited` | 429, or 403 with rate-limit evidence | 33 |
| `invalid_response` | redirect, unexpected status, size or content | 34 |
| `forbidden_ambiguous` | 403 without rate-limit evidence | 35 |
| other | audit, OCI, repository or internal errors | 1 |

`candidate_cli` adds `50` (invalid or mismatched candidate, or an unmet
publication condition) and `52` (publication failed). These numbers belong to
the updater; the harness uses its own classes. An unhandled exception is
never an exit 0. A rate limit that cannot be waited out within the budget is
**deferred**: the plan ends `deferred` (green) and the next scheduled run
retries; nothing is stored. Diagnostics list status, destination host and
path, `Retry-After`, rate-limit headers, request id and attempt; never
headers with credentials, query strings or bodies.

## Outcomes

Plan outcomes: `noop`, `candidate`, `deferred`, `stale`, or a failed job.
Publish outcomes: `published` or `stale`. The report job prints exactly one
verdict:

| Verdict | Meaning |
|---|---|
| `PUBLISHED ... (commit ...)` | The only outcome meaning an update reached the target. |
| `NO UPDATE` | Latest eligible release already pinned; nothing validated. |
| `DEFERRED, NOT validated, NOT published` | Discovery postponed (rate limit); no candidate was evaluated. Recovers on the next scheduled run. |
| `STALE, NOT published` | The target moved before planning or publication. |
| `VALIDATION FAILED, NOT published` | Validation failed, was cancelled or was skipped. |
| `FAILED, NOT published` | Planning or publication failed, or the plan state was unknown. |

**Nothing is published** when: discovery fails or is inconclusive; the plan is
anything but `candidate`; any matrix leg fails, is cancelled or skipped; the
artifact or any identity, binding or regeneration check fails; the ref or event
is not allowlisted; the checkout is dirty or not on the planned base; the
target moved; or the push fails.

## Manual development workflow versus automatic updates

| | Automatic updater | `wrapper-validation.yml` |
|---|---|---|
| Purpose | Publish validated upstream updates | Validate hand-made wrapper changes |
| Trigger | schedule, dispatch | push to branches other than `main`, `exp/**` and `rehearsal/**`, and pull requests to `main`, both only when `tracker/`, `scripts/ci/`, `repository.yml`, `.gitattributes` or the workflow change |
| Writes | Yes, `publish` only | Never (`contents: read`) |
| Checks | static, smoke, migrate, apparmor | those plus `mcpcfg`, `keydur`, harness self-test |
| Authorizes publication | Yes (by passing) | **No**: a pass here authorizes nothing |

## Troubleshooting

- **Run is green but nothing changed:** read the report verdict. `NO UPDATE`,
  `DEFERRED` and `STALE` are green by design.
- **Plan failed, exit 30/33/34/35:** transient or rate-limit trouble; the next
  schedule retries. Check the `UPDATER_RESULT kind=... exit=... deferred=...`
  line on stderr.
- **Exit 32 (`auth`):** the token was rejected. Set repository variable
  `WEALTHFOLIO_UPDATER_AUTH` to `none` as a stop-gap, or fix the token source.
- **Exit 31 (`missing`):** an upstream release or manifest is gone. Do not
  edit the repository by hand to force it; investigate upstream.
- **Plan fails on a non-automatic state or version mismatch:** the audited
  upstream and the OCI target disagree, or repository state is invalid.
  Fix the repository state; the updater will not guess.
- **Exit 50:** a candidate or condition check failed (identity, binding,
  artifact or regeneration mismatch). Treat as a possible integrity problem and
  read the first error line.
- **Validation failed:** open the failing matrix leg; the harness summary lists
  per-check classes (see the harness README). The candidate is not published.
- **Exit 52 or `stale` repeatedly:** something else is writing to the target
  branch. Re-run after it settles.
- **Run skipped entirely:** the dispatch ref is not on the allowlist.

## Local use

All commands run from the repository root. The unit tests need only the
Python standard library and no network, Docker or credentials:

```bash
python3 -m unittest discover -s scripts/wealthfolio_updater/tests -p 'test_*.py'
```

A read-only audit of the current repository against upstream (needs network,
an exact commit SHA and a clean worktree; writes only the Markdown report):

```bash
python3 -m scripts.wealthfolio_updater.audit_cli \
  --repository-root . \
  --expected-git-sha "$(git rev-parse HEAD)" \
  --markdown-output /tmp/wealthfolio-audit.md
```

The rehearsal and publication paths are exercised offline with temporary Git
repositories and a local bare remote (`tests/test_candidate_pipeline.py`);
nothing there writes to a real remote.

## Package layout

```text
models.py          semantic and wrapper versions, enums
repository.py      repository-state validation, byte-exact edits
policy.py          release selection and plan states
git_guard.py       full-SHA validation, stale-base detection
discovery.py       strict GitHub release parsing and pagination
github_http.py     guarded read-only GitHub transport (opaque token)
ghcr_http.py       guarded anonymous GHCR challenge, token, manifest
oci.py             digest verification, platform and attestation checks
transport.py       failure classification and bounded retry
audit*.py          read-only audit composition, execution, report, CLI
candidate.py       identity, artifact, verification, publication
candidate_cli.py   plan | verify | publish
tests/             offline unit and workflow-contract tests
```

Network code is separate from parsing and policy, uses fixed destinations and
fails closed instead of following destinations supplied by responses.

## Design notes and leftovers

- Why three stages: discovery needs network, validation needs containers and
  publication needs write access. Giving each only what it needs keeps write
  access away from code that runs upstream images and from the artifact.
- Why regenerate instead of trusting the artifact: the publisher derives the
  bytes itself from the base tree, so a corrupted or substituted artifact can
  fail a check but cannot change what is committed.
- Why no locks or state: staleness checks are enough for the intended
  concurrency, and the next scheduled run starts from the new base.
- **Components outside the production path.** The code and tests still
  contain the `PREBUILT` distribution mode and `PREBUILT_BOOTSTRAP` plan state,
  the `REVIEW_REQUIRED` and `BLOCK_MAJOR` policy states with their approval
  input, a reference to a `.github/wealthfolio-updater-state.json` state path
  in the audit code, and the standalone `update_cli.py`. No workflow calls
  them and no tracked file uses them; the production path is always
  `LOCAL_BUILD` with the latest-stable policy, and `update_local_build_files`
  rejects any other mode. They are not part of the architecture described
  above.
