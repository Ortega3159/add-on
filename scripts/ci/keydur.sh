#!/usr/bin/env bash
# Wrapper-change regression: master-key durability and its failure handling.
#   keydur.sh --candidate DIR [--arch native|amd64|arm64]
#
# The REAL run.sh of the candidate image runs on disposable volumes. Faults are
# injected by shadowing individual commands (sync, mv, mktemp, openssl) through
# PATH with small wrappers that either fail on demand or pass through to the real
# tool, and log every call so the production sequence is observable. The
# production code is never modified or re-implemented here.
#
# Scope: these are controlled error-handling tests. They are NOT evidence of
# power-loss durability (fsync(2) semantics are the kernel's and storage's).
. "$(dirname "${BASH_SOURCE[0]}")/lib.sh"
ci_init keydur
ci_parse "$@"
ci_need_dir candidate "$CAND"
ci_require_docker
ci_arch_check
require_lf "$CAND"
describe_tracker candidate candidate "$CAND" "$CAND_ID" "$CAND_SHA"
VER=$(tracker_version candidate "$CAND")
[ -n "$VER" ] || finish 10 "config.yml has no parsable version"

ci_build candidate "$CAND" candidate "$VER"; lap "image built (no cache)"
IMG=$BUILT_IMAGE

# --- fault wrappers -----------------------------------------------------------
FAULT="$CI_TMP/fault"; FLOG="$CI_TMP/faultlog"; mkdir -p "$FAULT" "$FLOG"; chmod 0777 "$FLOG"
mkwrap() { # NAME REAL-COMMAND-LINE
  cat > "$FAULT/$1" <<EOF
#!/bin/sh
printf '%s\n' "$1 \$*" >> /faultlog/calls
case "$1" in
  sync) case "\$1" in \${FAULT_SYNC_GLOB:-__never__}) echo "fault-injection: sync \$1 refused" >&2; exit 1 ;; esac ;;
  mv)      [ "\${FAULT_MV:-}" = 1 ]      && { echo "fault-injection: mv refused" >&2; exit 1; } ;;
  mktemp)  [ "\${FAULT_MKTEMP:-}" = 1 ]  && { echo "fault-injection: mktemp refused" >&2; exit 1; } ;;
  openssl) [ "\${FAULT_OPENSSL:-}" = 1 ] && { echo "fault-injection: openssl refused" >&2; exit 1; } ;;
esac
exec $2 "\$@"
EOF
  chmod 0755 "$FAULT/$1"
}
mkwrap sync    "/bin/busybox sync"
mkwrap mv      "/bin/busybox mv"
mkwrap mktemp  "/bin/busybox mktemp"
mkwrap openssl "/usr/bin/openssl"
FARGS=(-v "$FAULT":/fault:ro -v "$FLOG":/faultlog -e "PATH=/fault:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin")
: > "$FLOG/calls"; chmod 0666 "$FLOG/calls"

vol() { ci_volume "$1"; V=$CI_VOL; ci_seed_options "$IMG" "$V"; }
inspect_data() { docker run --rm -v "$1":/data --entrypoint sh "$IMG" -c "$2"; }   # read-only helpers
key_fp()  { inspect_data "$1" 'sha256sum /data/.wf_secret_key 2>/dev/null | cut -c1-16'; }
key_meta() { inspect_data "$1" 'stat -c "%a %u:%g" /data/.wf_secret_key 2>/dev/null'; }
leftovers() { inspect_data "$1" 'ls -A /data | grep -c "^\.wf_secret_key\.tmp\." || true'; }
calls_reset() { : > "$FLOG/calls"; }

# fail_run LABEL VOLUME EXPECTED-MESSAGE [docker env...] : startup must abort
fail_run() {
  local label=$1 v=$2 want=$3; shift 3
  local rc
  calls_reset
  timeout 90 docker run --rm --init --tmpfs /tmp -v "$v":/data "${FARGS[@]}" "$@" "$IMG" >"$CI_TMP/run.out" 2>&1; rc=$?
  [ "$rc" -ne 0 ] && [ "$rc" -ne 124 ] || { sed 's/^/    log: /' "$CI_TMP/run.out" | tail -5; finish 10 "$label: startup did not abort (exit $rc)"; }
  grep -q 'Starting Wealthfolio' "$CI_TMP/run.out" && finish 10 "$label: the server was started despite the failure"
  grep -qF -- "$want" "$CI_TMP/run.out" || { sed 's/^/    log: /' "$CI_TMP/run.out" | tail -5; finish 10 "$label: missing error message '$want'"; }
}

# Never print or leak the key: compare the log against the real key bytes.
no_key_in() { # LABEL VOLUME LOGFILE
  local k; k=$(inspect_data "$2" 'cat /data/.wf_secret_key 2>/dev/null')
  [ -n "$k" ] || finish 20 "$1: no key to compare the log against (inconclusive)"
  grep -qF -- "$k" "$3" && finish 10 "$1: key material appears in the log"
  return 0
}

keyshaped_absent() { # LABEL LOGFILE : a generated key is 32 bytes of base64 = 43 chars + "="
  grep -Eq '[A-Za-z0-9+/]{43}=' "$2" && finish 10 "$1: key-shaped material appears in the log"
  return 0
}

# ===== 1. fresh installation: sequence, ownership, restart, existing secret ====
vol fresh; VF=$V
inspect_data "$VF" 'touch /data/.wf_secret_key.tmp.stale-from-old-boot'    # stale temp file from an old interrupted boot
calls_reset
ci_start candidate app "$IMG" "$VF" "$CAND" "${FARGS[@]}"; NAME=$CI_CNAME
SEQ=$(grep -E '^(sync|mv) ' "$FLOG/calls" | sed -E 's|\.tmp\.[A-Za-z0-9]+|.tmp.X|' | tr '\n' ';')
WANT='sync /data/.wf_secret_key.tmp.X;mv /data/.wf_secret_key.tmp.X /data/.wf_secret_key;sync /data;'
[ "$SEQ" = "$WANT" ] || finish 10 "fresh install: unexpected durability sequence: $SEQ"
lap "fresh install: sync(temp) -> rename -> sync(directory) before the server started"
[ "$(docker exec "$NAME" sh -c 'ls -A /data | grep -c "^\.wf_secret_key\.tmp\." || true')" = 0 ] || finish 10 "stale or own temporary key file left behind"
[ "$(docker exec "$NAME" stat -c '%a %u:%g' /data/.wf_secret_key)" = "600 0:0" ] || finish 10 "key is not root:root mode 0600"
ci_login candidate
seed_fixture candidate "Key Cash" 1 ci-provider CI-SYNTHETIC-VALUE
K1=$(key_fingerprint "$NAME"); [ -n "$K1" ] || finish 10 "no key after fresh start"
calls_reset
docker restart "$NAME" >/dev/null || finish 20 "docker restart failed"
ci_wait_up candidate "$NAME"; ci_login candidate
[ "$(key_fingerprint "$NAME")" = "$K1" ] || finish 10 "key bytes changed across a normal restart"
secret_matches ci-provider CI-SYNTHETIC-VALUE || finish 10 "encrypted secret unreadable after restart"
SEQ=$(grep -E '^(sync|mv) ' "$FLOG/calls" | tr '\n' ';')
[ "$SEQ" = 'sync /data/.wf_secret_key;sync /data;' ] || finish 10 "restart: existing key was not synchronized (file, then directory): $SEQ"
lap "restart: same key bytes, secret readable, existing key and directory synchronized before start"
docker logs "$NAME" > "$CI_TMP/app.log" 2>&1; no_key_in "fresh install" "$VF" "$CI_TMP/app.log"
docker stop "$NAME" >/dev/null 2>&1

# ===== 2. failures before the key is installed ================================
for spec in \
  "temporary file creation|FAULT_MKTEMP=1|Unable to create a temporary master-key file" \
  "key generation|FAULT_OPENSSL=1|Unable to generate the Wealthfolio master key" \
  "temporary key synchronization|FAULT_SYNC_GLOB=/data/.wf_secret_key.tmp.*|Unable to synchronize the temporary Wealthfolio master key" \
  "rename|FAULT_MV=1|Unable to persist the Wealthfolio master key"; do
  IFS='|' read -r label fault msg <<<"$spec"
  vol "f-${label%% *}"; FV=$V
  fail_run "$label failure" "$FV" "$msg" -e "$fault"
  [ -z "$(key_fp "$FV")" ] || finish 10 "$label failure: a final key was installed"
  [ "$(leftovers "$FV")" = 0 ] || finish 10 "$label failure: this run's temporary file was left behind"
  keyshaped_absent "$label failure" "$CI_TMP/run.out"   # no key was installed: scan for anything key-shaped
  lap "$label failure: aborted, no final key, no temporary file"
done

# ===== 3. directory sync fails AFTER the rename ===============================
vol dirfail; VD=$V
fail_run "post-rename directory synchronization failure" "$VD" "Unable to synchronize the master key directory" -e "FAULT_SYNC_GLOB=/data"
F1=$(key_fp "$VD"); [ -n "$F1" ] || finish 10 "post-rename failure: the installed key was removed"
[ "$(key_meta "$VD")" = "600 0:0" ] || finish 10 "post-rename failure: installed key has wrong owner or mode"
[ "$(leftovers "$VD")" = 0 ] || finish 10 "post-rename failure: temporary file left behind"
grep -q 'Do not delete or regenerate the key' "$CI_TMP/run.out" || finish 10 "post-rename failure: recovery guidance missing"
no_key_in "post-rename failure" "$VD" "$CI_TMP/run.out"
lap "post-rename directory sync failure: startup aborted, installed key preserved ($F1)"
# retry after the fault is removed: same key is reused and startup succeeds
calls_reset
ci_start candidate retry "$IMG" "$VD" "$CAND" "${FARGS[@]}"; NAME=$CI_CNAME
[ "$(key_fingerprint "$NAME")" = "$F1" ] || finish 10 "retry generated or changed the key"
grep -q 'Using the existing Wealthfolio master key' <(docker logs "$NAME" 2>&1) || finish 10 "retry did not reuse the existing key"
grep -q '^sync /data$' "$FLOG/calls" || finish 10 "retry did not re-synchronize the directory"
lap "retry after fault removal: same key reused, durability re-established, server started"
docker logs "$NAME" > "$CI_TMP/retry.log" 2>&1; no_key_in "retry" "$VD" "$CI_TMP/retry.log"
ci_login candidate
seed_fixture candidate "Retry Cash" 1 ci-provider CI-SYNTHETIC-VALUE
docker stop "$NAME" >/dev/null 2>&1

# ===== 4. existing key: synchronization failures preserve it ==================
for spec in "existing key file|/data/.wf_secret_key|the stored master key" "existing key directory|/data|the master key directory"; do
  IFS='|' read -r label glob msg <<<"$spec"
  fail_run "$label synchronization failure" "$VD" "Unable to synchronize $msg" -e "FAULT_SYNC_GLOB=$glob"
  [ "$(key_fp "$VD")" = "$F1" ] || finish 10 "$label failure: the existing key changed or disappeared"
  grep -q 'Do not delete or regenerate the key' "$CI_TMP/run.out" || finish 10 "$label failure: recovery guidance missing"
  no_key_in "$label failure" "$VD" "$CI_TMP/run.out"
  lap "$label synchronization failure: aborted, key preserved"
done

# ===== 5. missing, empty, symlinked key; existing data ========================
# 5a. key missing while data exists (volume VD holds a database from the retry above)
inspect_data "$VD" 'rm /data/.wf_secret_key'   # test setup on a disposable volume only
fail_run "missing key with existing data" "$VD" "master key is missing"
[ -z "$(key_fp "$VD")" ] || finish 10 "a replacement key was generated although data exists"
lap "missing key with existing data: aborted, no replacement generated"
# 5b. empty key is still rejected and left alone
inspect_data "$VD" ': > /data/.wf_secret_key'
fail_run "empty key" "$VD" "stored Wealthfolio master key is empty"
[ "$(inspect_data "$VD" 'wc -c < /data/.wf_secret_key')" = 0 ] || finish 10 "an empty key was rewritten"
lap "empty key: rejection preserved, file untouched"
# 5c. symlink and non-regular key paths
inspect_data "$VD" 'rm /data/.wf_secret_key; ln -s /etc/hostname /data/.wf_secret_key'
fail_run "symlinked key" "$VD" "must not be a symbolic link"
[ "$(inspect_data "$VD" 'readlink /data/.wf_secret_key')" = /etc/hostname ] || finish 10 "the symlink was modified"
inspect_data "$VD" 'rm /data/.wf_secret_key; mkdir /data/.wf_secret_key'
fail_run "directory as key" "$VD" "exists but is not a regular file"
lap "symlink and non-regular key paths: protection unchanged"

finish 0 "master-key durability and failure handling verified on $NATIVE_ARCH (controlled faults; not power-loss evidence)"
