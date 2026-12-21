#!/usr/bin/env bash
# Candidate validation entry point (the single interface for CI and for IMPL-4).
#   validate.sh --candidate DIR --origin DIR [--arch native|amd64|arm64]
#               [--candidate-id ID] [--candidate-sha SHA]
#               [--origin-id ID] [--origin-sha SHA]
#               [--require-version-bump] [--self-test] [--regression] [--result-file FILE]
#
# Runs, in order and WITHOUT short-circuiting: static, smoke, migrate, apparmor
# (plus mcpcfg and keydur with --regression, for changes to the wrapper itself).
# Every check always reports; a check that is unsupported or inconclusive is
# never counted as a pass. With --self-test the harness negative controls and
# classification cases run after the candidate checks and are reported separately;
# if they fail the overall verdict is HARNESS (20) unless the candidate failed (10).
#
# Exit status = class of the highest-precedence failing check:
#   10 candidate > 20 harness/inconclusive > 40 unsupported > 31 upstream artifact
#   > 32 registry access > 30 transient infrastructure ; 0 only if all checks passed.
. "$(dirname "${BASH_SOURCE[0]}")/lib.sh"
ci_init validate
ci_parse "$@"
ci_need_dir candidate "$CAND"
ci_need_dir origin "$ORIGIN"
HERE=$CI_DIR

echo "== identities"
describe_tracker candidate candidate "$CAND" "$CAND_ID" "$CAND_SHA"
describe_tracker origin origin "$ORIGIN" "$ORIGIN_ID" "$ORIGIN_SHA"
echo "  requested architecture: $ARCH; runner: $(uname -sm)"

declare -a NAMES=() CODES=() REASONS=() SECS=()
COMMON=(--candidate "$CAND" --arch "$ARCH")
[ -n "$CAND_ID" ] && COMMON+=(--candidate-id "$CAND_ID")
[ -n "$CAND_SHA" ] && COMMON+=(--candidate-sha "$CAND_SHA")
ORIG=(--origin "$ORIGIN"); [ -n "$ORIGIN_ID" ] && ORIG+=(--origin-id "$ORIGIN_ID"); [ -n "$ORIGIN_SHA" ] && ORIG+=(--origin-sha "$ORIGIN_SHA")
[ "$REQUIRE_BUMP" = 1 ] && ORIG+=(--require-version-bump)
for kv in ${CI_OPTIONS[@]+"${CI_OPTIONS[@]}"}; do COMMON+=(--option "$kv"); done

run_check() { # NAME SCRIPT ARGS...
  local name=$1 script=$2 start rc line; shift 2
  echo; echo "== $name"
  start=$SECONDS
  timeout "${CI_CHECK_TIMEOUT:-1200}" bash "$HERE/$script" "$@" 2>&1 | tee "$CI_TMP/$name.log"
  rc=${PIPESTATUS[0]}
  line=$(grep '^CI_RESULT' "$CI_TMP/$name.log" | tail -1)
  case "$rc" in
    0|10|20|30|31|32|40) ;;
    124) rc=20; line='CI_RESULT reason="check timed out"' ;;
    *)   rc=20; line="CI_RESULT reason=\"unexpected exit status $rc\"" ;;
  esac
  if [ -z "$line" ]; then rc=$([ "$rc" = 0 ] && echo 20 || echo "$rc"); line='CI_RESULT reason="no result line produced"'; fi
  NAMES+=("$name"); CODES+=("$rc"); SECS+=($((SECONDS - start)))
  REASONS+=("$(printf '%s' "$line" | sed -n 's/.*reason="\(.*\)"$/\1/p')")
}

run_check static  static.sh  "${COMMON[@]}"
run_check smoke   smoke.sh   "${COMMON[@]}"
run_check migrate migrate.sh "${COMMON[@]}" "${ORIG[@]}"
run_check apparmor apparmor.sh "${COMMON[@]}"
# Wrapper-change regression (opt-in; not part of the per-update validation).
if [ "$REGRESSION" = 1 ]; then
  run_check mcpcfg mcpcfg.sh "${COMMON[@]}"
  run_check keydur keydur.sh "${COMMON[@]}"
fi

# --- verdict ------------------------------------------------------------------
VERDICT=0
for prec in 10 20 40 31 32 30; do
  for c in "${CODES[@]}"; do [ "$c" = "$prec" ] && { VERDICT=$prec; break 2; }; done
done
for c in "${CODES[@]}"; do [ "$c" != 0 ] && [ "$VERDICT" = 0 ] && VERDICT=20; done   # any unknown non-zero is inconclusive

SELF_RC=""
if [ "$SELFTEST" = 1 ]; then
  echo; echo "== self-test (harness negative controls and classification)"
  s=$SECONDS
  bash "$HERE/negatives.sh" "${COMMON[@]}" 2>&1 | tee "$CI_TMP/negatives.log"; N_RC=${PIPESTATUS[0]}
  bash "$HERE/classify-test.sh" "${COMMON[@]}" 2>&1 | tee "$CI_TMP/classify.log"; C_RC=${PIPESTATUS[0]}
  SELF_RC=$(( N_RC != 0 || C_RC != 0 ? 20 : 0 ))
  SELF_SECS=$((SECONDS - s))
  # A failing or inconclusive self-test means the harness itself cannot be trusted: the overall
  # result is HARNESS (20) unless the candidate already failed outright (10, which outranks it).
  # It never turns a candidate failure into anything else, and a pass never changes the verdict.
  if [ "$SELF_RC" != 0 ] && [ "$VERDICT" != 10 ]; then VERDICT=20; fi
fi

echo; echo "== summary (candidate ${CAND_SHA:-n/a}, origin ${ORIGIN_SHA:-n/a}, $(uname -m))"
printf '  %-10s %-6s %-18s %5s  %s\n' CHECK CODE CLASS SECS REASON
for i in "${!NAMES[@]}"; do
  printf '  %-10s %-6s %-18s %5s  %s\n' "${NAMES[$i]}" "${CODES[$i]}" "$(class_name "${CODES[$i]}")" "${SECS[$i]}" "${REASONS[$i]}"
done
[ -n "$SELF_RC" ] && printf '  %-10s %-6s %-18s %5s  %s\n' self-test "$SELF_RC" "$(class_name "$SELF_RC")" "$SELF_SECS" "harness negative controls and classification cases (a failure makes the overall verdict HARNESS)"
echo "  verdict: $(class_name "$VERDICT") ($VERDICT)"

if [ -n "${GITHUB_STEP_SUMMARY:-}" ]; then
  {
    echo "### Wrapper validation (${ARCH}, $(uname -m))"
    echo "| Check | Code | Class | Seconds | Reason |"; echo "|---|---|---|---|---|"
    for i in "${!NAMES[@]}"; do echo "| ${NAMES[$i]} | ${CODES[$i]} | $(class_name "${CODES[$i]}") | ${SECS[$i]} | ${REASONS[$i]} |"; done
    [ -n "$SELF_RC" ] && echo "| self-test | $SELF_RC | $(class_name "$SELF_RC") | $SELF_SECS | a failure makes the overall verdict HARNESS |"
    echo; echo "**Verdict: $(class_name "$VERDICT") ($VERDICT)**"
    echo; echo "candidate sha: \`${CAND_SHA:-n/a}\` · origin sha: \`${ORIGIN_SHA:-n/a}\`"
  } >> "$GITHUB_STEP_SUMMARY"
fi

if [ -n "$RESULT_FILE" ]; then
  jq -n --arg arch "$([ "$ARCH" = native ] && uname -m || echo "$ARCH")" --arg csha "$CAND_SHA" --arg osha "$ORIGIN_SHA" --argjson verdict "$VERDICT" \
        --arg cver "$(tracker_version candidate "$CAND")" --arg over "$(tracker_version origin "$ORIGIN")" \
        --arg names "${NAMES[*]}" --arg codes "${CODES[*]}" --arg secs "${SECS[*]}" \
    '{architecture:$arch,candidate:{sha:$csha,wrapper:$cver},origin:{sha:$osha,wrapper:$over},verdict:$verdict,
      checks:([$names,$codes,$secs]|map(split(" "))|transpose|map({name:.[0],code:(.[1]|tonumber),seconds:(.[2]|tonumber)}))}' > "$RESULT_FILE" \
    || echo "  warning: could not write $RESULT_FILE"
fi
finish "$VERDICT" "validation verdict $(class_name "$VERDICT")"
