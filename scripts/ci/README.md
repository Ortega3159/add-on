# Wrapper validation harness

Bash scripts that validate a candidate state of `tracker/` (the Home Assistant
wrapper) on the **native** architecture of the machine they run on. They are
called by the automatic update pipeline (see the
[updater documentation](../wealthfolio_updater/README.md)) and by the manual
development workflow `.github/workflows/wrapper-validation.yml`. Nothing here
publishes, pushes or modifies the repository.

## What runs where

| Level | Checks | When |
|---|---|---|
| **Automatic candidate validation** | `static`, `smoke`, `migrate`, `apparmor` | Every automatic upstream update, on native `amd64` and `arm64`, with `--require-version-bump`. No `--regression`, no `--self-test`. |
| **Development validation** | the four above, plus `mcpcfg`, `keydur` (`--regression`) and the harness self-test (`--self-test`) | Manual wrapper development: `wrapper-validation.yml`, or locally. |
| **HAOS integration validation** | Supervisor-managed app lifecycle, schema and option migration, Supervisor-loaded AppArmor, real install, update and restart | By hand on a disposable Home Assistant OS installation (see [below](#home-assistant-os-integration-validation)). Not part of any workflow. |

The automatic pipeline deliberately does not run the regression checks: they
test wrapper code (`run.sh`, options), which an upstream update does not
change, and would multiply the cost of every update.

## Interface

```text
scripts/ci/validate.sh --candidate DIR --origin DIR [options]
```

| Option | Meaning |
|---|---|
| `--candidate DIR` | A `tracker/`-shaped directory (`Dockerfile`, `config.yml`, `run.sh`, `apparmor.txt`). Must be LF; CR characters fail the run. |
| `--origin DIR` | The previously published wrapper, **chosen by the caller**, used as the migration origin. Historical files may be CRLF. |
| `--candidate-id` / `--candidate-sha` | Labels recorded in logs and the summary. |
| `--origin-id` / `--origin-sha` | Same, for the origin. The caller must pass the real SHA. |
| `--arch native\|amd64\|arm64` | Expected architecture. Anything other than the machine's own is `UNSUPPORTED` (40); emulation is never accepted. |
| `--option key=<json>` | Extra option written to the synthetic `options.json`, for example `--option mcp_enabled=true`. |
| `--require-version-bump` | Fail (10) if the tracked wrapper files (`Dockerfile`, `config.yml`, `run.sh`, `apparmor.txt`) differ from the origin but `version:` is unchanged. For release candidates. |
| `--regression` | Also run `mcpcfg.sh` and `keydur.sh`. Their results are part of the verdict. |
| `--self-test` | Also run `negatives.sh` and `classify-test.sh`. A failing self-test makes the overall verdict HARNESS (20) unless the candidate already failed (10). A passing self-test never changes the verdict. |
| `--result-file FILE` | Write a JSON summary (identities, per-check code and seconds, verdict). |

Each check also runs alone with the same options: `static.sh`, `smoke.sh`,
`migrate.sh`, `apparmor.sh`, `mcpcfg.sh`, `keydur.sh`, `negatives.sh`,
`classify-test.sh`.

**Dependencies:** `bash`, `docker` (reachable daemon), `curl`, `jq`, `git`,
`timeout` and coreutils. `static.sh` also needs `apparmor_parser`; `apparmor.sh`
also needs passwordless `sudo`, `aa-status`, and a readable `dmesg` or
`journalctl -k`. A missing dependency is class 40, never a pass.

**Candidate and origin.** The candidate is the tree under test. The origin is
the wrapper as currently published; `migrate.sh` builds it from its own pinned
digest, writes synthetic data with it, then starts the candidate on the same
volume. The automatic pipeline passes the planned base commit's `tracker/`;
the development workflow passes the tip of `main` (or a pull request's base).
The harness refuses to test a candidate older than its origin.

## Checks

| Script | What it proves |
|---|---|
| `static.sh` | Sources are LF; `run.sh` parses as POSIX `sh`; wrapper version, upstream version and digest are well formed and consistent; the raw AppArmor profile compiles. |
| `smoke.sh` | The image builds without cache and meets the contract (platform, root user, `CMD`, labels); starts; `/healthz` answers (liveness only, never accepted as proof by itself); unauthenticated and wrong-password requests get 401; login works; `/mcp` is disabled by default (the absent-route statuses, 404/405, are required); an authenticated account, activities and a secret are created through the REST API and read back; all of it, and the master key, survive a restart. |
| `migrate.sh` | The origin writes 1 account, 40 activities and 1 secret to a disposable volume; the candidate starts on it and preserves them and the master key, again after a restart. Refuses downgrades. This is synthetic migration evidence, not coverage of every real data state. |
| `apparmor.sh` | See [AppArmor levels](#apparmor-levels). UNSUPPORTED where the kernel cannot enforce AppArmor. |
| `mcpcfg.sh` | *Wrapper regression.* The `mcp_enabled` option on the candidate's real `run.sh`: config, schema and translation contract; absent and `false` are disabled; an inherited `WF_MCP_ENABLED` never overrides the option in either direction; every non-boolean value (`"true"`, `"false"`, null, number, object, array) disables MCP with a warning that never prints the value; `true` enables it (401 without a token and with a session cookie only); a synthetic personal access token initializes an MCP session and a bad one gets 401; REST keeps working; disabling and re-enabling on the same data keeps a previously created token valid. |
| `keydur.sh` | *Wrapper regression.* Master-key durability on the candidate's real `run.sh`; see [Controlled fault injection](#controlled-fault-injection). |
| `negatives.sh` | *Self-test.* Deliberately broken candidates (missing layout, data outside `/data`, authentication bypass, MCP forced on in `run.sh`, wrong data path on upgrade) must each fail with class 10. A fault that is not detected fails the script. |
| `classify-test.sh` | *Self-test.* A stub `docker` injects pull and build failures to prove classes 20, 30, 31, 32 and 40 are assigned correctly, and a stub `sudo` with canned logs proves that a new AppArmor denial is never hidden by an older identical-looking one. No real service is disturbed. |

The synthetic credentials in `fixtures/` (a throwaway password and its Argon2id
hash) are test data, not secrets. No market-data provider is contacted; the
only outbound request is the informational update probe in `apparmor.sh`.

### AppArmor levels

Reported separately; each gates the next. `apparmor.sh` runs on a standalone
Docker host that enforces AppArmor:

| Level | Evidence |
|---|---|
| L1 | The raw committed profile compiles (syntax). |
| L2 | The profile and its server child profile load and are listed. |
| L3 | The profile is assigned to the container. |
| L4 | The server process runs in the child profile in enforce mode. |
| L6 | A deliberate forbidden write is denied **and** an audit record is attributed to it. Run before L5 so that "no denials" is only believed once auditing is shown to work in the same run. |
| L5 | Legitimate startup, authenticated operations and a restart succeed with **zero** attributable denials. |

Notes on interpretation:

- The L6 deliberate write is performed through `docker exec`, which starts in
  the container's top-level profile, so it demonstrates enforcement and audit
  detection for the **parent profile**. A denial by the server *child* profile
  is not exercised (the script says so); child confinement is shown by L4 and
  by L5, where the server's real operations produce no denials.
- Denials seen after the outbound update probe, including the previously
  investigated CPU-cache denials, are listed as **informational**, never gate,
  and are reported separately from denials during legitimate operations.
- Audit events are compared by their kernel audit serial, never by text.
- `apparmor.sh` reads `dmesg` or `journalctl -k`. That fits a Linux runner
  with standalone Docker. On Home Assistant OS the audit records were observed
  in the full system journal instead, which is one reason HAOS validation is a
  separate, manual level.

### Controlled fault injection

`keydur.sh` runs the **real** `run.sh` of the candidate image on disposable
volumes. Faults are injected by shadowing `sync`, `mv`, `mktemp` and `openssl`
through `PATH` with small wrappers that either pass through or fail on demand.
The wrappers log every call, so the test also asserts the real order: sync of
the temporary key, rename, sync of the directory for a new key; sync of the key
file and then the directory for an existing key. Nothing in the production
script is modified or re-implemented. It covers:

- fresh install, normal restart and unchanged key bytes, ownership and mode
  (`root`, `0600`), a secret that stays readable, a stale temporary file;
- failures before installation (temporary file, generation, temporary sync,
  rename): startup aborts, no final key, no leftover temporary file;
- a directory-sync failure after the rename: startup aborts, the installed key
  is preserved, and a retry without the fault reuses the same key;
- sync failures with an existing key (file, directory): startup aborts, key
  bytes unchanged;
- a missing key while data exists (no replacement is created), an empty key, a
  symbolic link and a directory at the key path;
- no key material in any log (compared against the real key bytes, and a
  key-shaped scan when no key exists).

**These are controlled error-handling tests. They are not power-loss tests**
and say nothing about what `fsync` achieves on real storage.

## Result classes and the overall verdict

Every script ends with one line, `CI_RESULT check=... class=... code=...
reason="..."`, and its exit status is the code.

| Code | Class | Meaning | Publication |
|---|---|---|---|
| 0 | PASS | The check ran and passed | allowed only if every check passes |
| 10 | CANDIDATE | The candidate is incompatible or violates an assertion | blocked |
| 20 | HARNESS | Harness error, unrecognized failure or inconclusive evidence | blocked |
| 30 | INFRA_TRANSIENT | Network or registry trouble after bounded retries | blocked; retry later |
| 31 | UPSTREAM_ARTIFACT | The pinned upstream artifact is missing or lacks this platform | blocked |
| 32 | REGISTRY_ACCESS | Authentication, access or rate-limit failure; says nothing about the artifact | blocked |
| 40 | UNSUPPORTED | A required capability is absent (AppArmor, native architecture, tools) | blocked |

`validate.sh` runs every selected check, never skips one, and exits with the
highest-precedence class among failures: 10, then 20, 40, 31, 32, 30. It is 0
only if every check passed. An unknown exit status or a missing result line is
20. **Unsupported, inconclusive and failed checks are never a successful
validation**: a run on a machine without AppArmor ends `UNSUPPORTED (40)` even
though every other check passed. With `--self-test`, a failing self-test makes
the verdict 20 unless a candidate failure (10) already outranks it. The stale
candidate condition belongs to the publication stage and is not defined here.

These status numbers are the harness's own and are not the updater's exit codes.

## Environments

- **Local WSL with Docker Desktop:** the kernel has no AppArmor, so
  `apparmor.sh` returns UNSUPPORTED (40) and `validate.sh` cannot return PASS.
  All other checks run. Do not read a local run as AppArmor evidence.
- **GitHub native runners** (`ubuntu-24.04`, `ubuntu-24.04-arm`) enforce AppArmor
  for standalone Docker. That is real enforcement evidence for the profile, but
  it is **not** Home Assistant Supervisor integration evidence: standalone
  Docker loads and assigns the profile itself, and the Supervisor does that on
  Home Assistant OS.
- An `arm64` result must come from a native arm64 machine; emulation is
  rejected.

## Home Assistant OS integration validation

Not automated. On a disposable Home Assistant OS installation (never a
production system, never real data), the procedure that has been used is:

1. Install the previously published wrapper as a local app, set the required
   options, start it and create synthetic data (account, activities, secret).
   Record the master-key fingerprint (a hash, never the key).
2. Replace the app files with the candidate and let the Supervisor update it.
   Check that the Supervisor accepts the schema, that new options appear with
   their defaults, that existing options and data are kept and that the key
   fingerprint is unchanged.
3. Toggle options through the Supervisor, restart and re-check behavior (for
   example MCP disabled, enabled, disabled, re-enabled).
4. Confirm the Supervisor-loaded profile is in enforce mode for the app and its
   server child, then review the system journal for denials during startup,
   operations, restarts and a fresh installation. A denial is analyzed, never
   silenced by widening the profile.
5. Restore the laboratory to its clean snapshot afterwards.

Connection details and virtual-machine locations of any laboratory are private
and are not documented here.

## Conventions

- Disposable resources are named `ciw-<pid>-<epoch>-...`, tracked, and removed
  by exact name on every exit. Nothing is pruned. The upstream base image
  pulled by digest is a shared cache and is left in place. After a run,
  `docker ps -a`, `docker volume ls` and `docker images` should show no `ciw-`
  entries.
- Waits are bounded (`CI_START_TIMEOUT` 60 s, `CI_BUILD_TIMEOUT` 900 s,
  `CI_CHECK_TIMEOUT` 1200 s per check); diagnostics are the last 15 log lines
  with `WF_*` values redacted. The master key is compared by fingerprint and
  never printed.
- `negatives.sh` injects faults into disposable copies of the candidate; the
  real sources are never edited.
