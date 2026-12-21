# Wrapper validation harness

Bash scripts that validate a candidate state of `tracker/` (the Home Assistant
wrapper) on the **native** architecture of the machine they run on. They are used
by `.github/workflows/wrapper-validation.yml` for manual development and are the
interface the future automatic candidate pipeline will call. Nothing here
publishes, pushes or modifies the repository.

## Interface

```
scripts/ci/validate.sh --candidate DIR --origin DIR [options]
```

| Option | Meaning |
|---|---|
| `--candidate DIR` | A `tracker/`-shaped directory (`Dockerfile`, `config.yml`, `run.sh`, `apparmor.txt`). Must be LF; CR characters fail the run. |
| `--origin DIR` | The previously published wrapper, **chosen by the caller**, used as migration origin. Historical files may be CRLF. |
| `--candidate-id / --candidate-sha` | Labels recorded in logs and the summary. |
| `--origin-id / --origin-sha` | Same, for the origin. The caller must pass the real SHA. |
| `--arch native\|amd64\|arm64` | Expected architecture. Anything other than the runner's own is `UNSUPPORTED` (40); emulation is never accepted. |
| `--option key=<json>` | Extra Home Assistant option written to `options.json` (e.g. `--option mcp_enabled=true` in a later work item). |
| `--require-version-bump` | Fail (10) if tracker content differs from the origin but `version:` is unchanged. For release candidates; off for intermediate development. |
| `--self-test` | Also run the harness negative controls and the classification cases. Reported separately; not part of the candidate verdict. |
| `--result-file FILE` | Write a JSON summary (identities, per-check code and seconds, verdict). |

Individual checks can be run on their own with the same options:
`static.sh`, `smoke.sh`, `migrate.sh`, `apparmor.sh`, `negatives.sh`, `classify-test.sh`.

## Checks

| Script | What it proves |
|---|---|
| `static.sh` | Sources are LF; `run.sh` parses; version, upstream version and digest are well formed and consistent; the raw AppArmor profile compiles. |
| `smoke.sh` | Image builds without cache and meets the contract (platform, root user, `CMD`, labels); starts; `/healthz` (liveness only); unauthenticated and wrong-password requests get 401; login works; `/mcp` is not reachable by default; an authenticated account, activity and secret are created and read back; all survive a restart together with the master key. |
| `migrate.sh` | The origin (built from its own pinned digest) writes 1 account, 40 activities and 1 secret to a disposable volume; the candidate starts on that volume and preserves them and the key, again after a restart. Refuses downgrades. |
| `apparmor.sh` | Runtime AppArmor levels L1–L6 (see the script header): compile, load, container assignment, server-process confinement, a deliberate denial with an attributed audit record (run first, so "no denials" is only believed once auditing is shown to work), and legitimate startup and operations that must produce **zero** attributable denials. Denials after the outbound update probe are listed but informational. Audit events are compared by kernel audit serial, never by text. Standalone Docker only; **not** equivalent to the Home Assistant Supervisor integration. |
| `negatives.sh` | Broken candidates (missing layout, data outside `/data`, auth bypass, wrong data path on upgrade) must fail with class 10. |
| `classify-test.sh` | A stub `docker` injects pull/build failures to prove classes 20, 30, 31, 32 and 40 are assigned correctly (12 cases), and a stub `sudo` with canned logs proves that a new denial is never hidden by an older identical-looking one (2 cases). No real service is disturbed. |

## Result classes

Every script ends with one line: `CI_RESULT check=… class=… code=… reason="…"`, and its exit status is the code.

| Code | Class | Meaning | Publication |
|---|---|---|---|
| 0 | PASS | The check ran and passed | allowed only if every check passes |
| 10 | CANDIDATE | The candidate is incompatible or violates an assertion | blocked |
| 20 | HARNESS | Harness error, unrecognised failure, or inconclusive evidence | blocked |
| 30 | INFRA_TRANSIENT | Network or registry trouble after bounded retries | blocked; retry later |
| 31 | UPSTREAM_ARTIFACT | The pinned upstream artifact is missing or lacks this platform | blocked |
| 32 | REGISTRY_ACCESS | Authentication, access or rate-limit failure; says nothing about the artifact | blocked |
| 40 | UNSUPPORTED | A required capability is absent (AppArmor, native arch, tools) | blocked |

`validate.sh` runs every check, never skips one, and exits with the highest-precedence failing class
(10 > 20 > 40 > 31 > 32 > 30). Missing or inconclusive validation is never a pass. A stale-candidate class
belongs to the publication stage and is not defined here.

## Conventions

* Disposable resources are named `ciw-<pid>-<epoch>-…`, tracked, and removed by exact name on every exit.
  Nothing is pruned. The upstream base image pulled by digest is a shared cache and is left in place.
* Synthetic credentials only: the password and Argon2id hash in `fixtures/` are throwaway test data, not secrets.
  No market-data provider is contacted; the only outbound request is the informational update probe in `apparmor.sh`.
* Waits are bounded (`CI_START_TIMEOUT`, `CI_BUILD_TIMEOUT`, `CI_CHECK_TIMEOUT`); diagnostics are the last 15 log lines,
  with `WF_*` values redacted. The master key is compared by fingerprint and never printed.
* Dependencies: `bash`, `docker`, `curl`, `jq`, `git`, coreutils. `apparmor.sh` also needs `sudo`, `apparmor_parser`, `aa-status`
  and readable `dmesg` or `journalctl -k`.

## Extension points

* MCP (later work item): pass `--option mcp_enabled=true` and add the enabled-case assertion next to the default-disabled
  check in `smoke.sh`; the environment is derived from `config.yml`, so removing the static variable needs no harness change.
* The migration origin is always an input; the caller decides what "previously published" means.
