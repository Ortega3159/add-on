#!/usr/bin/env bash
# Runtime AppArmor validation on a standalone Docker host that enforces AppArmor.
#   apparmor.sh --candidate DIR [--arch native|amd64|arm64]
#
# Evidence levels, reported separately (each one gates the next):
#   L1 raw profile compiles      L2 profile loaded       L3 assigned to the container
#   L4 server process confined by the child profile (enforce)
#   L6 a deliberate forbidden write is denied AND an audit record is attributed to it
#      (run before L5 so that "no denials" below is only believed once the audit
#      mechanism has been shown to work in this very run)
#   L5 legitimate startup and operations succeed with ZERO attributable denials
# Informational, never gating: denials after the outbound update probe.
# Standalone Docker is NOT the Home Assistant Supervisor integration: the
# Supervisor loads and assigns the profile itself and audit goes to journald.
. "$(dirname "${BASH_SOURCE[0]}")/lib.sh"
ci_init apparmor
ci_parse "$@"
ci_need_dir candidate "$CAND"

# --- capability gate: an unsupported environment is never a pass --------------
AA_ENABLED_FILE=${AA_ENABLED_FILE:-/sys/module/apparmor/parameters/enabled}
[ "$(cat "$AA_ENABLED_FILE" 2>/dev/null)" = Y ] || finish 40 "AppArmor is not enabled in this kernel ($AA_ENABLED_FILE); enforcement NOT validated"
ci_require_docker
ci_arch_check
docker info --format '{{json .SecurityOptions}}' | grep -q apparmor || finish 40 "docker reports no AppArmor support; enforcement NOT validated"
command -v apparmor_parser >/dev/null 2>&1 || finish 40 "apparmor_parser is not installed"
command -v aa-status >/dev/null 2>&1 || finish 40 "aa-status is not installed"
sudo -n true 2>/dev/null || finish 40 "passwordless sudo is required to load profiles and read audit logs"
SRC_DMESG=no; SRC_JOURNAL=no
sudo -n dmesg >/dev/null 2>&1 && SRC_DMESG=yes
sudo -n journalctl -k --no-pager -n 1 >/dev/null 2>&1 && SRC_JOURNAL=yes
[ "$SRC_DMESG$SRC_JOURNAL" != nono ] || finish 40 "neither dmesg nor journalctl -k is readable; denials cannot be observed"
echo "  parser: $(apparmor_parser --version | head -1); audit sources: dmesg=$SRC_DMESG journal=$SRC_JOURNAL"
require_lf "$CAND"
describe_tracker candidate candidate "$CAND" "$CAND_ID" "$CAND_SHA"

PROFILE=$(awk '/^profile /{print $2; exit}' "$CAND/apparmor.txt")
CHILD=$(sed -n 's|^[[:space:]]*/usr/local/bin/wealthfolio-server[[:space:]]\{1,\}cx[[:space:]]*->[[:space:]]*\([^[:space:],]*\).*|\1|p' "$CAND/apparmor.txt" | head -1)
[ -n "$PROFILE" ] && [ -n "$CHILD" ] || finish 10 "cannot read profile and server child-profile names from apparmor.txt"

# --- L1/L2: syntax and load of the RAW committed file --------------------------
apparmor_parser -QK -p "$CAND/apparmor.txt" >/dev/null 2>"$CI_TMP/aa.err" \
  || { grep -v 'Cache read/write disabled' "$CI_TMP/aa.err" | head -5; finish 10 "L1: raw profile does not compile"; }
echo "  L1 syntax: raw profile compiles"
CI_PROFILE_FILE=$(cd "$CAND" && pwd)/apparmor.txt
sudo -n apparmor_parser -r -W "$CI_PROFILE_FILE" 2>"$CI_TMP/load.err" || { head -5 "$CI_TMP/load.err"; finish 10 "L2: profile failed to load"; }
sudo -n aa-status 2>/dev/null | grep -qE "^[[:space:]]+$PROFILE\$" || finish 10 "L2: profile $PROFILE not listed after load"
sudo -n aa-status 2>/dev/null | grep -qE "^[[:space:]]+$PROFILE//$CHILD\$" || finish 10 "L2: child profile $PROFILE//$CHILD not listed after load"
echo "  L2 loaded: $PROFILE and $PROFILE//$CHILD are listed"

AUDIT_PROFILE=$PROFILE   # audit_records / new_records / describe_records live in lib.sh
audit_records > "$CI_TMP/audit.start"

VER=$(tracker_version candidate "$CAND")
ci_build candidate "$CAND" candidate "$VER"; IMG=$BUILT_IMAGE
ci_volume data; VOL=$CI_VOL
ci_seed_options "$IMG" "$VOL"
ci_start candidate app "$IMG" "$VOL" "$CAND" --security-opt "apparmor=$PROFILE"; NAME=$CI_CNAME

# --- L3/L4 --------------------------------------------------------------------
ASSIGNED=$(docker inspect -f '{{.AppArmorProfile}}' "$NAME")
[ "$ASSIGNED" = "$PROFILE" ] || finish 10 "L3: container profile is '$ASSIGNED', expected '$PROFILE'"
echo "  L3 assigned to container: $ASSIGNED"
PID=$(docker top "$NAME" -eo pid,args | awk '/\/usr\/local\/bin\/wealthfolio-server/{print $1; exit}')
[ -n "$PID" ] || finish 20 "cannot find the server process in the container"
DOMAIN=$(sudo -n cat "/proc/$PID/attr/current" 2>/dev/null)
[ "$DOMAIN" = "$PROFILE//$CHILD (enforce)" ] || finish 10 "L4: server process domain is '$DOMAIN', expected '$PROFILE//$CHILD (enforce)'"
echo "  L4 server process confined: $DOMAIN"

# --- L6: deliberate denial and its audit attribution (before the clean-run claim) -
TARGET="/root/aa-negctl-$CI_RUN"
if docker exec "$NAME" sh -c "touch '$TARGET'" >/dev/null 2>&1; then
  finish 10 "L6: a forbidden write succeeded; the profile is not enforcing"
fi
REC=""
for _ in 1 2 3 4 5 6 7 8 9 10; do
  REC=$(new_records "$CI_TMP/audit.start" | grep -F "name=\"$TARGET\"" | head -1)
  [ -n "$REC" ] && break
  sleep 1
done
if [ -z "$REC" ]; then
  # Diagnostics only (no effect on the verdict): what the audit sources can see.
  echo "  L6 diagnostics: baseline records=$(wc -l < "$CI_TMP/audit.start") current records=$(audit_records | wc -l)"
  echo "  L6 diagnostics: raw kernel lines mentioning the target (any profile), last 3:"
  { sudo -n dmesg --color=never 2>/dev/null; sudo -n journalctl -k --no-pager 2>/dev/null; } | grep -F "aa-negctl-$CI_RUN" | tail -3 | cut -c1-300 | sed 's/^/      /'
fi
[ -n "$REC" ] || finish 20 "L6: the write was refused but no audit record for it was observed (dmesg=$SRC_DMESG journal=$SRC_JOURNAL); denials cannot be observed, so 'no denials' would be meaningless"
REC_PROFILE=$(printf '%s' "$REC" | grep -o 'profile="[^"]*"' | head -1)
REC_COMM=$(printf '%s' "$REC" | grep -o 'comm="[^"]*"' | head -1)
REC_OP=$(printf '%s' "$REC" | grep -o 'operation="[^"]*"' | head -1)
case "$REC_PROFILE" in
  "profile=\"$PROFILE\"") WHO="parent profile (docker exec starts in the container's top-level profile)" ;;
  "profile=\"$PROFILE//$CHILD\"") WHO="server child profile" ;;
  *) finish 20 "L6: denial attributed to an unexpected profile ($REC_PROFILE)" ;;
esac
echo "  L6 denial observed: $REC_PROFILE $REC_COMM $REC_OP -> attributed to the $WHO"
echo "     scope: this proves enforcement and audit detection for the parent profile; a denial by the server child profile was NOT exercised."

# --- L5: legitimate operations; any other attributable denial since start fails --
ci_login candidate
seed_fixture candidate "AA Cash" 1 aa-provider AA-SYNTHETIC-VALUE
docker restart "$NAME" >/dev/null || finish 20 "docker restart failed"
ci_wait_up candidate "$NAME"; ci_login candidate
curl -s -m 10 -b "$COOKIES" "$BASE/accounts" | grep -q 'AA Cash' || finish 10 "L5: data lost across a restart under the profile"
secret_matches aa-provider AA-SYNTHETIC-VALUE || finish 10 "L5: secret unreadable under the profile"
sleep 2
new_records "$CI_TMP/audit.start" > "$CI_TMP/audit.run"
grep -vF "name=\"$TARGET\"" "$CI_TMP/audit.run" > "$CI_TMP/audit.legit" || true
if [ -s "$CI_TMP/audit.legit" ]; then
  echo "  L5 UNEXPECTED attributable denials during startup and legitimate operations:"
  describe_records "$CI_TMP/audit.legit"
  finish 10 "L5: $(wc -l < "$CI_TMP/audit.legit") attributable denial(s) during startup and legitimate operations; profile or upstream behaviour needs review"
fi
echo "  L5 legitimate startup, operations and restart succeeded with 0 attributable denials (the deliberate L6 denial excluded)"

# --- informational: outbound probe; CPU-cache denials stay visible --------------
cat "$CI_TMP/audit.start" "$CI_TMP/audit.run" > "$CI_TMP/audit.base2"
curl -s -m 25 -b "$COOKIES" -o /dev/null -w '  info: outbound check-update probe HTTP %{http_code} (external dependency; not gating)\n' "$BASE/app/check-update"
sleep 2
new_records "$CI_TMP/audit.base2" > "$CI_TMP/audit.probe"
if [ -s "$CI_TMP/audit.probe" ]; then
  echo "  info: $(wc -l < "$CI_TMP/audit.probe") denial record(s) after the probe (informational; profile NOT changed):"
  describe_records "$CI_TMP/audit.probe"
else
  echo "  info: no denials recorded after the probe"
fi
docker stop "$NAME" >/dev/null 2>&1
finish 0 "AppArmor L1-L6 passed on standalone Docker ($NATIVE_ARCH); not equivalent to HAOS Supervisor integration"
