#!/usr/bin/env bash
# Harness self-test, part 2: failure classification under controlled fault
# injection. A stub `docker` placed first on PATH fakes only `pull` and `build`
# failures (everything else is delegated to the real docker), so no registry or
# network service is touched or disturbed.
#   classify-test.sh --candidate DIR
. "$(dirname "${BASH_SOURCE[0]}")/lib.sh"
ci_init classify
ci_parse "$@"
ci_need_dir candidate "$CAND"
ci_require_docker
ci_arch_check
HERE=$CI_DIR
REAL_DOCKER=$(command -v docker)

mkdir -p "$CI_TMP/stub"
cat > "$CI_TMP/stub/docker" <<'STUB'
#!/bin/sh
case "$1" in
  pull)
    if [ -n "${STUB_PULL_ERR:-}" ]; then printf '%s\n' "$STUB_PULL_ERR" >&2; exit 1; fi
    if [ -n "${STUB_PULL_OK:-}" ]; then exit 0; fi ;;
  build)
    if [ -n "${STUB_BUILD_ERR:-}" ]; then printf '%s\n' "$STUB_BUILD_ERR" >&2; exit 1; fi ;;
esac
exec "$REAL_DOCKER" "$@"
STUB
chmod +x "$CI_TMP/stub/docker"

BAD=0
case_run() { # NAME EXPECTED ENV-ASSIGNMENTS... -- COMMAND...
  local name=$1 want=$2 got; shift 2
  local -a envs=()
  while [ "$1" != -- ]; do envs+=("$1"); shift; done; shift
  env ${envs[@]+"${envs[@]}"} "$@" >"$CI_TMP/out" 2>&1; got=$?
  printf '  classify[%s]: expected=%s got=%s %s\n' "$name" "$want" "$got" "$(grep '^CI_RESULT' "$CI_TMP/out" | tail -1 | sed 's/.*class=\([A-Z_]*\).*/\1/')"
  [ "$got" = "$want" ] || BAD=1
}
S="PATH=$CI_TMP/stub:$PATH"; R="REAL_DOCKER=$REAL_DOCKER"; Q="CI_PULL_BACKOFF=0 0"
SMOKE=(bash "$HERE/smoke.sh" --candidate "$CAND" --arch "$ARCH")

case_run pull-manifest-unknown   31 "$S" "$R" "$Q" "STUB_PULL_ERR=Error response from daemon: manifest unknown" -- "${SMOKE[@]}"
case_run pull-no-platform        31 "$S" "$R" "$Q" "STUB_PULL_ERR=no matching manifest for linux/arm64/v8 in the manifest list entries" -- "${SMOKE[@]}"
case_run pull-access-denied      32 "$S" "$R" "$Q" "STUB_PULL_ERR=denied: requested access to the resource is denied" -- "${SMOKE[@]}"
case_run pull-rate-limited       32 "$S" "$R" "$Q" "STUB_PULL_ERR=toomanyrequests: rate limit exceeded" -- "${SMOKE[@]}"
case_run pull-tls-timeout        30 "$S" "$R" "$Q" "STUB_PULL_ERR=net/http: TLS handshake timeout" -- "${SMOKE[@]}"
case_run pull-unrecognised       20 "$S" "$R" "$Q" "STUB_PULL_ERR=something the harness has never seen" -- "${SMOKE[@]}"
case_run build-network-error     30 "$S" "$R" "STUB_PULL_OK=1" "STUB_BUILD_ERR=ERROR: fetch https://dl-cdn.alpinelinux.org/x: temporary error (try again later)" -- "${SMOKE[@]}"
case_run build-layout-error      10 "$S" "$R" "STUB_PULL_OK=1" "STUB_BUILD_ERR=process did not complete successfully: exit code: 1 (test -d /app/dist)" -- "${SMOKE[@]}"
case_run missing-candidate       20 -- bash "$HERE/smoke.sh" --candidate "$CI_TMP/does-not-exist"
case_run unknown-argument        20 -- bash "$HERE/smoke.sh" --nonsense x
WRONG=$([ "$ARCH" = amd64 ] && echo arm64 || echo amd64)
case_run wrong-architecture      40 -- bash "$HERE/smoke.sh" --candidate "$CAND" --arch "$WRONG"
printf 'N' > "$CI_TMP/aa-disabled"
case_run apparmor-unsupported    40 "AA_ENABLED_FILE=$CI_TMP/aa-disabled" -- bash "$HERE/apparmor.sh" --candidate "$CAND"

# --- audit comparison: a new denial must never be hidden by an older identical one ----
cat > "$CI_TMP/stub/sudo" <<'STUB'
#!/bin/sh
[ "$1" = "-n" ] && shift
case "$1" in
  true) exit 0 ;;
  dmesg) cat "$STUB_DMESG" ;;
  journalctl) cat "$STUB_JOURNAL" ;;
esac
STUB
chmod +x "$CI_TMP/stub/sudo"
rec() { # SERIAL PROFILE NAME
  printf 'apparmor="DENIED" operation="open" class="file" profile="%s" name="%s" pid=7 comm="x"' "$2" "$3"; }
dm() { printf '[ 1.0] audit: type=1400 audit(1766300000.1:%s): %s\n' "$1" "$(rec "$@")"; }
jn() { printf 'Dec 21 00:00:00 h kernel: audit: type=1400 audit(1766300000.1:%s): %s\n' "$1" "$(rec "$@")"; }
: > "$CI_TMP/none"
dm 101 wealthfolio /sys/old > "$CI_TMP/d.base"
{ dm 101 wealthfolio /sys/old; dm 150 wealthfolio /sys/old; } > "$CI_TMP/d.newserial"
dm 201 wealthfolio /root/neg > "$CI_TMP/d.one"
{ dm 201 wealthfolio /root/neg; dm 202 wealthfolio//wealthfolio-server /sys/a; dm 203 wealthfolio /sys/b; } > "$CI_TMP/d.three"
dm 301 wealthfolio /root/neg > "$CI_TMP/d.dup"; jn 301 wealthfolio /root/neg > "$CI_TMP/j.dup"
dm 401 docker-default /x > "$CI_TMP/d.other"
{ dm 101 wealthfolio /sys/old; dm 150 wealthfolio /sys/old; } > "$CI_TMP/d.mixed"; jn 150 wealthfolio /sys/old > "$CI_TMP/j.mixed"
audit_case() { # NAME EXPECTED BASE-DMESG BASE-JOURNAL NOW-DMESG NOW-JOURNAL   (files under $CI_TMP)
  local n
  PATH="$CI_TMP/stub:$PATH" AUDIT_PROFILE=wealthfolio STUB_DMESG="$CI_TMP/$3" STUB_JOURNAL="$CI_TMP/$4" \
    bash -c ". '$HERE/lib.sh'; audit_records" > "$CI_TMP/audit.base"
  n=$(PATH="$CI_TMP/stub:$PATH" AUDIT_PROFILE=wealthfolio STUB_DMESG="$CI_TMP/$5" STUB_JOURNAL="$CI_TMP/$6" \
    bash -c ". '$HERE/lib.sh'; new_records '$CI_TMP/audit.base'" | wc -l)
  printf '  audit[%s]: expected=%s got=%s\n' "$1" "$2" "$n"
  [ "$n" = "$2" ] || BAD=1
}
audit_case empty-baseline-no-new              0 none   none d.other none
audit_case empty-baseline-one-new             1 none   none d.one   none
audit_case empty-baseline-three-new           3 none   none d.three none
audit_case empty-baseline-dmesg+journal-dedup 1 none   none d.dup   j.dup
audit_case nonempty-baseline-unchanged        0 d.base none d.base  none
audit_case nonempty-baseline-new-serial       1 d.base none d.newserial none
audit_case nonempty-baseline-new-in-journal   1 d.base none d.base  j.mixed
audit_case unrelated-profile-only             0 none   none d.other none
# an unreadable baseline must be an error, never "everything is new" or "nothing is new"
if PATH="$CI_TMP/stub:$PATH" AUDIT_PROFILE=wealthfolio STUB_DMESG="$CI_TMP/d.one" STUB_JOURNAL="$CI_TMP/none" \
     bash -c ". '$HERE/lib.sh'; new_records '$CI_TMP/missing-baseline'" >/dev/null 2>&1; then
  echo "  audit[missing-baseline-is-an-error]: expected=error got=success"; BAD=1
else echo "  audit[missing-baseline-is-an-error]: expected=error got=error"; fi

lap "classification cases complete"
[ "$BAD" = 0 ] || finish 20 "at least one failure class was not assigned as expected"
finish 0 "all failure-injection cases produced the expected class"
