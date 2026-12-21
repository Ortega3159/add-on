#!/usr/bin/env bash
# Shared helpers for the Wealthfolio wrapper validation harness.
# Sourced by the check scripts; not executed directly. See README.md.
#
# Result classes (exit codes):
#   0 PASS | 10 CANDIDATE | 20 HARNESS/inconclusive | 30 INFRA_TRANSIENT
#   31 UPSTREAM_ARTIFACT (missing/incompatible) | 32 REGISTRY_ACCESS | 40 UNSUPPORTED
# A check that cannot run or cannot reach a verdict never returns 0.

[ -n "${CI_LIB_LOADED:-}" ] && return 0
CI_LIB_LOADED=1
set -u

CI_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
CI_PASSWORD='labpass-synthetic'   # synthetic; matches fixtures/synthetic-auth.phc
CI_PHC=$(tr -d '\n' < "$CI_DIR/fixtures/synthetic-auth.phc" 2>/dev/null || true)
JSON='content-type: application/json'
CI_PULL_BACKOFF=${CI_PULL_BACKOFF:-"5 10"}     # seconds between the 3 pull attempts
CI_BUILD_TIMEOUT=${CI_BUILD_TIMEOUT:-900}
CI_START_TIMEOUT=${CI_START_TIMEOUT:-60}       # seconds to wait for /healthz

# ---------------------------------------------------------------- results ----
class_name() {
  case "$1" in
    0) echo PASS ;; 10) echo CANDIDATE ;; 20) echo HARNESS ;; 30) echo INFRA_TRANSIENT ;;
    31) echo UPSTREAM_ARTIFACT ;; 32) echo REGISTRY_ACCESS ;; 40) echo UNSUPPORTED ;; *) echo UNKNOWN ;;
  esac
}

# finish CODE REASON : print the single machine-readable result line and exit.
finish() {
  printf 'CI_RESULT check=%s class=%s code=%s reason="%s"\n' \
    "${CI_CHECK:-unknown}" "$(class_name "$1")" "$1" "$2"
  exit "$1"
}

lap() { printf '  [%4ss] %s\n' "$SECONDS" "$*"; }

# role-dependent failure: a defect in the candidate is CANDIDATE, in the
# migration origin it is only INCONCLUSIVE (the origin is not what we judge).
role_finish() { # ROLE REASON
  if [ "$1" = candidate ]; then finish 10 "$2"; else finish 20 "origin: $2"; fi
}

# ------------------------------------------------------ resource ownership ----
CI_CONTAINERS=(); CI_VOLUMES=(); CI_IMAGES=(); CI_PROFILE_FILE=""; CI_TMP=""

ci_init() { # CHECK-NAME
  CI_CHECK=$1
  CI_RUN="ciw-$$-$(date +%s)"
  CI_TMP=$(mktemp -d "${TMPDIR:-/tmp}/$CI_RUN.XXXXXX") || { CI_TMP=""; finish 20 "cannot create temp dir"; }
  trap '_ci_on_exit' EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM
}

_ci_on_exit() {
  local rc=$?
  ci_cleanup
  exit "$rc"
}

# Removes only resources this run created (exact names). Never prunes; the
# upstream base image pulled by digest is a shared cache and is left alone.
ci_cleanup() {
  local c v i n=0 vn=0 imn=0 prof=""
  for c in ${CI_CONTAINERS[@]+"${CI_CONTAINERS[@]}"}; do
    docker inspect "$c" >/dev/null 2>&1 && docker rm -f "$c" >/dev/null 2>&1 && n=$((n+1))
  done
  for v in ${CI_VOLUMES[@]+"${CI_VOLUMES[@]}"}; do
    docker volume inspect "$v" >/dev/null 2>&1 && docker volume rm "$v" >/dev/null 2>&1 && vn=$((vn+1))
  done
  for i in ${CI_IMAGES[@]+"${CI_IMAGES[@]}"}; do
    docker image inspect "$i" >/dev/null 2>&1 && docker rmi -f "$i" >/dev/null 2>&1 && imn=$((imn+1))
  done
  if [ -n "$CI_PROFILE_FILE" ]; then
    sudo -n apparmor_parser -R "$CI_PROFILE_FILE" >/dev/null 2>&1 && prof=" profile=unloaded" || prof=" profile=UNLOAD-FAILED"
  fi
  if [ -n "$CI_TMP" ] && [ -d "$CI_TMP" ]; then
    case "$CI_TMP" in "${TMPDIR:-/tmp}"/ciw-*) rm -r -- "$CI_TMP" ;; esac
  fi
  echo "  cleanup: containers=$n volumes=$vn images=$imn tmpdir=removed$prof"
}

# ------------------------------------------------------------- arguments ----
# shellcheck disable=SC2034  # option globals are consumed by the scripts that source this file
ci_parse() {
  CAND=""; ORIGIN=""; CAND_ID=""; ORIGIN_ID=""; CAND_SHA=""; ORIGIN_SHA=""
  ARCH=native; REQUIRE_BUMP=0; RESULT_FILE=""; SELFTEST=0; REGRESSION=0; CI_OPTIONS=()
  while [ $# -gt 0 ]; do
    case "$1" in
      --require-version-bump) REQUIRE_BUMP=1; shift; continue ;;
      --self-test) SELFTEST=1; shift; continue ;;
      --regression) REGRESSION=1; shift; continue ;;
    esac
    [ $# -ge 2 ] || finish 20 "missing value for $1"
    case "$1" in
      --candidate) CAND=$2 ;;       --origin) ORIGIN=$2 ;;
      --candidate-id) CAND_ID=$2 ;; --origin-id) ORIGIN_ID=$2 ;;
      --candidate-sha) CAND_SHA=$2 ;; --origin-sha) ORIGIN_SHA=$2 ;;
      --arch) ARCH=$2 ;;            --result-file) RESULT_FILE=$2 ;;
      --option) CI_OPTIONS+=("$2") ;;
      *) finish 20 "unknown argument: $1" ;;
    esac
    shift 2
  done
}

ci_need_dir() { # LABEL DIR
  [ -n "$2" ] || finish 20 "$1 directory not given"
  [ -d "$2" ] || finish 20 "$1 directory not found: $2"
  local f
  for f in Dockerfile config.yml run.sh apparmor.txt; do
    [ -f "$2/$f" ] || finish 20 "$1 directory lacks $f"
  done
}

# ------------------------------------------------- tracker source reading ----
# ROLE candidate: files must be LF (no CR is tolerated or hidden).
# ROLE origin: historical published bytes; CRLF is read as written and CRs are
# stripped only while *parsing* (the origin is built from its own files).
src_text() { # ROLE DIR FILE
  if [ "$1" = candidate ]; then cat "$2/$3"; else tr -d '\r' < "$2/$3"; fi
}

require_lf() { # DIR  (candidate only)
  local f
  for f in Dockerfile config.yml run.sh apparmor.txt; do
    if grep -q $'\r' "$1/$f"; then finish 10 "$f contains CR characters; committed sources must be LF"; fi
  done
}

tracker_version()  { src_text "$1" "$2" config.yml  | sed -n 's/^version: "\(.*\)"$/\1/p' | head -1; }
dockerfile_arg()   { src_text "$1" "$2" Dockerfile  | awk -F= -v k="ARG $3" '$1==k{print $2; exit}'; }

base_ref() { # ROLE DIR -> stdout ref
  local ver dig from
  ver=$(dockerfile_arg "$1" "$2" WEALTHFOLIO_VERSION)
  dig=$(dockerfile_arg "$1" "$2" WEALTHFOLIO_DIGEST)
  from=$(src_text "$1" "$2" Dockerfile | awk '/^FROM /{print $2; exit}')
  printf '%s' "$from" | sed "s|\${WEALTHFOLIO_VERSION}|$ver|; s|\${WEALTHFOLIO_DIGEST}|$dig|"
}

describe_tracker() { # LABEL ROLE DIR ID SHA
  local ver up dig
  ver=$(tracker_version "$2" "$3"); up=$(dockerfile_arg "$2" "$3" WEALTHFOLIO_VERSION); dig=$(dockerfile_arg "$2" "$3" WEALTHFOLIO_DIGEST)
  printf '  %-9s id=%s sha=%s wrapper=%s upstream=%s digest=%s\n' "$1" "${4:-n/a}" "${5:-n/a}" "${ver:-?}" "${up:-?}" "${dig:-?}"
}

env_args() { # ROLE DIR  -> prints "-e" "K=V" pairs from config.yml environment:
  src_text "$1" "$2" config.yml | awk '/^environment:/{f=1;next} /^[^ ]/{f=0} f&&NF{gsub(/"/,"");sub(/^ +/,"");sub(/: */,"=");print "-e\n" $0}'
}

# ----------------------------------------------------- environment checks ----
ci_require_docker() {
  command -v docker >/dev/null 2>&1 || finish 40 "docker is not installed"
  docker info >/dev/null 2>&1 || finish 40 "docker daemon is not reachable"
  command -v jq >/dev/null 2>&1 || finish 40 "jq is not installed"
  command -v curl >/dev/null 2>&1 || finish 40 "curl is not installed"
}

# Native only: emulated or cross-architecture execution is never accepted.
ci_arch_check() {
  local host dock
  case "$(uname -m)" in x86_64) host=amd64 ;; aarch64|arm64) host=arm64 ;; *) finish 40 "unsupported host architecture $(uname -m)" ;; esac
  dock=$(docker info --format '{{.Architecture}}')
  case "$dock" in x86_64) dock=amd64 ;; aarch64) dock=arm64 ;; esac
  [ "$dock" = "$host" ] || finish 40 "docker architecture $dock differs from host $host (emulation is not native validation)"
  [ "$ARCH" = native ] && ARCH=$host
  [ "$ARCH" = "$host" ] || finish 40 "requested architecture $ARCH but this runner is native $host"
  NATIVE_ARCH=$host
  BUILD_ARCH_NAME=$([ "$host" = arm64 ] && echo aarch64 || echo amd64)   # Home Assistant naming
}

# --------------------------------------------------------- pull and build ----
# Classify docker pull stderr. Prints the exit code to use.
classify_pull_error() { # FILE
  if   grep -qiE 'manifest unknown|name unknown|not found|invalid reference|no such manifest' "$1"; then echo 31
  elif grep -qiE 'no matching manifest' "$1"; then echo 31
  elif grep -qiE 'denied|unauthorized|forbidden|toomanyrequests|rate limit|authentication required' "$1"; then echo 32
  elif grep -qiE 'timeout|timed out|tls|eof|connection (refused|reset)|temporary failure|no such host|network is unreachable|service unavailable|bad gateway|i/o' "$1"; then echo 30
  else echo 20; fi
}

pull_base() { # ROLE DIR
  local ref attempt rc wait_for
  ref=$(base_ref "$1" "$2")
  case "$ref" in
    ghcr.io/*:*@sha256:????????????????????????????????????????????????????????????????) ;;
    *) role_finish "$1" "cannot derive a pinned upstream reference from Dockerfile (got: ${ref:-empty})" ;;
  esac
  attempt=0
  for wait_for in $CI_PULL_BACKOFF 0; do
    attempt=$((attempt+1))
    if docker pull -q "$ref" >/dev/null 2>"$CI_TMP/pull.err"; then return 0; fi
    rc=$(classify_pull_error "$CI_TMP/pull.err")
    tail -1 "$CI_TMP/pull.err" | cut -c1-200
    case "$rc" in
      31) finish 31 "upstream artifact missing or not available for this platform: $ref" ;;
      32) finish 32 "registry access, authentication or rate-limit failure while pulling $ref" ;;
      20) finish 20 "unrecognised pull failure for $ref" ;;
    esac
    [ "$attempt" -lt 3 ] && sleep "$wait_for"
  done
  finish 30 "pull of $ref failed after 3 attempts with transient errors"
}

# build ROLE DIR TAG-SUFFIX VERSION -> sets BUILT_IMAGE
ci_build() {
  local role=$1 dir=$2 sfx=$3 ver=$4 rc
  pull_base "$role" "$dir"
  BUILT_IMAGE="$CI_RUN-$sfx:test"
  CI_IMAGES+=("$BUILT_IMAGE")
  timeout "$CI_BUILD_TIMEOUT" docker build -q --no-cache \
    --build-arg BUILD_VERSION="$ver" --build-arg BUILD_ARCH="$BUILD_ARCH_NAME" \
    -t "$BUILT_IMAGE" "$dir" >/dev/null 2>"$CI_TMP/build.err"
  rc=$?
  [ "$rc" -eq 0 ] && return 0
  tail -4 "$CI_TMP/build.err" | cut -c1-200
  [ "$rc" -eq 124 ] && finish 20 "image build timed out after ${CI_BUILD_TIMEOUT}s (inconclusive)"
  if grep -qiE 'temporary error|network error|could not resolve|timed out|connection (refused|reset)|tls|i/o timeout|try again later' "$CI_TMP/build.err"; then
    finish 30 "image build failed on a network error (apk or registry)"
  fi
  role_finish "$role" "image build failed"
}

# ------------------------------------------------------ containers & HTTP ----
ci_volume() { # SUFFIX -> CI_VOL
  CI_VOL="$CI_RUN-$1"; CI_VOLUMES+=("$CI_VOL")
  docker volume create "$CI_VOL" >/dev/null || finish 20 "cannot create volume"
}

# Home Assistant-style options.json: required options plus --option k=<json>.
ci_seed_options() { # IMAGE VOLUME
  local opts kv k v
  opts=$(jq -cn --arg h "$CI_PHC" '{auth_password_hash:$h,cors_allow_origins:"http://127.0.0.1:8088",auth_token_ttl_minutes:60}') || finish 20 "jq failed"
  for kv in ${CI_OPTIONS[@]+"${CI_OPTIONS[@]}"}; do
    k=${kv%%=*}; v=${kv#*=}
    opts=$(printf '%s' "$opts" | jq -c --arg k "$k" --argjson v "$v" '.[$k]=$v') || finish 20 "invalid --option $kv"
  done
  docker run --rm -e OPTS="$opts" -v "$2":/data --entrypoint sh "$1" -c 'printf "%s" "$OPTS" > /data/options.json' \
    || finish 20 "cannot seed options.json"
}

diag_logs() { # NAME  (bounded, redacted)
  docker logs --tail 15 "$1" 2>&1 | sed -E 's/WF_[A-Z_]+=[^ ]*/WF_…=[redacted]/g' | cut -c1-200 | sed 's/^/    log: /'
}

# ci_start ROLE NAME IMAGE VOLUME DIR [docker-run args...]
ci_start() {
  local role=$1 name=$2 image=$3 vol=$4 dir=$5; shift 5
  local -a ea
  CI_CNAME="$CI_RUN-$name"; CI_CONTAINERS+=("$CI_CNAME")
  mapfile -t ea < <(env_args "$role" "$dir")
  docker run -d --name "$CI_CNAME" --init --tmpfs /tmp -p 127.0.0.1::8088 -v "$vol":/data \
    "${ea[@]}" "$@" "$image" >/dev/null || finish 20 "docker run failed"
  ci_wait_up "$role" "$CI_CNAME"
}

# Waits for /healthz (liveness only). Sets BASE (http://127.0.0.1:PORT/api/v1).
ci_wait_up() { # ROLE NAME
  local i port
  for i in $(seq $((CI_START_TIMEOUT * 2))); do
    port=$(docker port "$2" 8088/tcp 2>/dev/null | head -1 | sed 's/.*://')
    if [ -n "$port" ]; then
      BASE="http://127.0.0.1:$port/api/v1"
      curl -sf -m 2 "$BASE/healthz" >/dev/null 2>&1 && return 0
    fi
    if [ "$(docker inspect -f '{{.State.Running}}' "$2" 2>/dev/null)" != true ]; then
      diag_logs "$2"
      role_finish "$1" "container exited with code $(docker inspect -f '{{.State.ExitCode}}' "$2") during startup"
    fi
    sleep 0.5
  done
  diag_logs "$2"
  finish 20 "no healthy response within ${CI_START_TIMEOUT}s while the container kept running (inconclusive)"
}

http_code() { curl -s -m 10 -o /dev/null -w '%{http_code}' "$@"; }

# ci_login ROLE -> sets COOKIES
ci_login() {
  COOKIES="$CI_TMP/cookies.$RANDOM"
  [ "$(http_code -c "$COOKIES" -XPOST "$BASE/auth/login" -H "$JSON" -d "{\"password\":\"$CI_PASSWORD\"}")" = 200 ] \
    || role_finish "$1" "login with the synthetic credentials failed"
}

# api_post ROLE PATH BODY LABEL -> sets API_BODY, requires 2xx
api_post() {
  local code
  code=$(curl -s -m 20 -b "$COOKIES" -o "$CI_TMP/body" -w '%{http_code}' -XPOST "$BASE$2" -H "$JSON" -d "$3")
  API_BODY=$(cat "$CI_TMP/body" 2>/dev/null)
  case "$code" in 2??) return 0 ;; *) role_finish "$1" "$4 failed (HTTP $code)" ;; esac
}

activity_count() { curl -s -m 20 -b "$COOKIES" -XPOST "$BASE/activities/search" -H "$JSON" -d '{"page":0,"pageSize":1,"accountIdFilter":null}' | jq -er '.meta.totalRowCount' 2>/dev/null; }
key_fingerprint() { docker exec "$1" sha256sum /data/.wf_secret_key 2>/dev/null | cut -c1-16; }   # compared only, never printed

# Seed account + N activities + secret. Sets FIX_ACCOUNT_ID.
seed_fixture() { # ROLE ACCOUNT-NAME N SECRET-KEY SECRET-VALUE
  local i day
  api_post "$1" /accounts "{\"name\":\"$2\",\"accountType\":\"CASH\",\"currency\":\"USD\",\"isDefault\":true,\"isActive\":true}" "account creation"
  FIX_ACCOUNT_ID=$(printf '%s' "$API_BODY" | jq -er .id) || role_finish "$1" "account creation returned no id"
  for i in $(seq 1 "$3"); do
    day=$(printf '%02d' $((i % 28 + 1)))
    api_post "$1" /activities "{\"accountId\":\"$FIX_ACCOUNT_ID\",\"activityType\":\"DEPOSIT\",\"activityDate\":\"2026-03-${day}T00:00:00Z\",\"currency\":\"USD\",\"amount\":\"$((i*10))\",\"notes\":\"fixture $i\"}" "activity $i creation"
  done
  api_post "$1" /secrets "{\"secretKey\":\"$4\",\"secret\":\"$5\"}" "secret storage"
}

secret_matches() { curl -s -m 10 -b "$COOKIES" "$BASE/secrets?secretKey=$1" | grep -q "$2"; }

# Image contract shared by candidate and origin images.
check_image_contract() { # ROLE IMAGE
  local got want
  got=$(docker image inspect -f '{{.Os}}/{{.Architecture}} {{.Config.User}} {{json .Config.Cmd}}' "$2")
  want="linux/$NATIVE_ARCH root [\"/run.sh\"]"
  [ "$got" = "$want" ] || role_finish "$1" "image contract mismatch (got: $got)"
  [ "$(docker image inspect -f '{{index .Config.Labels "io.hass.type"}}' "$2")" = app ] || role_finish "$1" "label io.hass.type is not app"
  [ "$(docker image inspect -f '{{index .Config.Labels "io.hass.arch"}}' "$2")" = "$BUILD_ARCH_NAME" ] || role_finish "$1" "label io.hass.arch mismatch"
}

# ------------------------------------------------------------ AppArmor audit ----
# Audit records for this profile family, one per audit event. The identity of an
# event is the kernel audit serial "audit(<time>:<serial>)", which is unique per
# event, so a new denial can never be hidden by an older identical-looking one.
# The same event seen through dmesg and journald is merged. Format: ID|full record.
audit_records() {
  { sudo -n dmesg --color=never 2>/dev/null; sudo -n journalctl -k --no-pager 2>/dev/null; } \
    | grep 'apparmor="DENIED"' | grep -E "profile=\"$AUDIT_PROFILE(//[^\"]*)?\"" \
    | awk '{ if (match($0,/audit\([0-9.]+:[0-9]+\)/)) id=substr($0,RSTART,RLENGTH); else id="noid:" $0;
             if (!(id in s)) { s[id]=1; print id "|" $0 } }'
}
# Records not present in BASELINE-FILE (compared by event id). The baseline is
# loaded explicitly in BEGIN: the usual NR==FNR two-file idiom treats the second
# input as the first when the baseline is empty, which hides every new event.
new_records() {
  [ -f "$1" ] || { echo "new_records: baseline '$1' is not a file" >&2; return 1; }
  audit_records | awk -F'|' -v base="$1" '
    BEGIN { while ((getline line < base) > 0) { split(line, f, "|"); seen[f[1]] = 1 } close(base) }
    !($1 in seen)'
}
describe_records() { # FILE : "count profile op name"
  sed -E 's/^[^|]*\|//' "$1" | sed -E 's/.*(operation="[^"]*").*(profile="[^"]*").*(name="[^"]*").*/\2 \1 \3/' | sort | uniq -c | sed 's/^/      /'
}
