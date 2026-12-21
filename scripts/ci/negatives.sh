#!/usr/bin/env bash
# Harness self-test, part 1: deliberately broken candidates must FAIL with the
# expected class. A fault that is not detected makes this script fail.
#   negatives.sh --candidate DIR
# Faults are injected into disposable copies; the real sources are never edited.
. "$(dirname "${BASH_SOURCE[0]}")/lib.sh"
ci_init negatives
ci_parse "$@"
ci_need_dir candidate "$CAND"
ci_require_docker
ci_arch_check
require_lf "$CAND"
HERE=$CI_DIR

# mkfault NAME FILE SED-EXPR : copy the candidate and apply one edit; the edit must change the file.
mkfault() {
  local name=$1 file=$2 expr=$3
  mkdir -p "$CI_TMP/$name"
  cp "$CAND"/Dockerfile "$CAND"/config.yml "$CAND"/run.sh "$CAND"/apparmor.txt "$CI_TMP/$name/"
  sed -i "$expr" "$CI_TMP/$name/$file"
  if cmp -s "$CAND/$file" "$CI_TMP/$name/$file"; then
    finish 20 "fault '$name' did not alter $file; the harness no longer matches the wrapper sources"
  fi
}

mkfault layout  Dockerfile 's#/app/dist #/app/dist-gone #'
mkfault persist config.yml 's#^\(  WF_DB_PATH: \).*#\1"/tmp/wealthfolio.db"#'
mkfault noauth  config.yml 's#\(WF_AUTH_REQUIRED: \).*#\1"false"#'
sed -i 's#^export WF_AUTH_PASSWORD_HASH=.*#unset WF_AUTH_PASSWORD_HASH#' "$CI_TMP/noauth/run.sh"
cmp -s "$CAND/run.sh" "$CI_TMP/noauth/run.sh" && finish 20 "fault 'noauth' did not alter run.sh"
# MCP is now decided only by run.sh (no static WF_MCP_ENABLED in config.yml): force it on there.
mkfault mcpon   run.sh 's#^export WF_MCP_ENABLED=.*#export WF_MCP_ENABLED="true"#'
mkfault migpath config.yml 's#/data/wealthfolio/wealthfolio.db#/data/other/wealthfolio.db#'

BAD=0
expect() { # NAME EXPECTED-CODE COMMAND...
  local name=$1 want=$2 got out; shift 2
  out=$("$@" 2>&1); got=$?
  printf '  negative[%s]: expected=%s got=%s  %s\n' "$name" "$want" "$got" "$(printf '%s' "$out" | grep '^CI_RESULT' | tail -1 | sed 's/^CI_RESULT check=[a-z]* //')"
  if [ "$got" != "$want" ]; then
    BAD=1
    case "$got" in 30|31|32|40) echo "    -> infrastructure/capability result: negative control is INCONCLUSIVE, not a harness pass" ;; *) echo "    -> the injected fault was NOT classified as expected" ;; esac
  fi
}

expect layout  10 bash "$HERE/smoke.sh"   --candidate "$CI_TMP/layout"  --arch "$ARCH"
expect persist 10 bash "$HERE/smoke.sh"   --candidate "$CI_TMP/persist" --arch "$ARCH"
expect noauth  10 bash "$HERE/smoke.sh"   --candidate "$CI_TMP/noauth"  --arch "$ARCH"
expect mcpon   10 bash "$HERE/smoke.sh"   --candidate "$CI_TMP/mcpon"   --arch "$ARCH"
expect migpath 10 bash "$HERE/migrate.sh" --candidate "$CI_TMP/migpath" --origin "$CAND" --arch "$ARCH"
lap "negative controls complete"
[ "$BAD" = 0 ] || finish 20 "at least one negative control did not behave as expected"
finish 0 "all negative controls failed with the expected class"
