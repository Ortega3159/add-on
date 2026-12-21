#!/usr/bin/env bash
# Functional smoke validation of one candidate on the native architecture.
#   smoke.sh --candidate DIR [--arch native|amd64|arm64] [--option key=<json>]...
# Health alone is never accepted as proof: the check logs in and performs
# authenticated data operations, restarts, and verifies persistence.
. "$(dirname "${BASH_SOURCE[0]}")/lib.sh"
ci_init smoke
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
check_image_contract candidate "$IMG"
ci_volume data; VOL=$CI_VOL
ci_seed_options "$IMG" "$VOL"

ci_start candidate app "$IMG" "$VOL" "$CAND"; NAME=$CI_CNAME
lap "healthy (liveness only)"

# --- access control ----------------------------------------------------------
[ "$(http_code "$BASE/accounts")" = 401 ] || finish 10 "unauthenticated /accounts was not rejected with 401"
[ "$(http_code -XPOST "$BASE/auth/login" -H "$JSON" -d '{"password":"wrong-password"}')" = 401 ] || finish 10 "wrong password was not rejected with 401"
ci_login candidate
ROOT=${BASE%/api/v1}   # the MCP endpoint is /mcp at the server root, not under /api/v1
M_NOAUTH=$(http_code -XPOST "$ROOT/mcp" -H "$JSON" -d '{}')
M_COOKIE=$(http_code -b "$COOKIES" -XPOST "$ROOT/mcp" -H "$JSON" -d '{}')
M_GET=$(http_code "$ROOT/mcp")
# Measured on 3.14.0: enabled answers 401 to every method (auth required); disabled
# has no route (404/405). "Not 2xx" would also pass an enabled endpoint, so require the
# absent-route statuses.
for c in "$M_NOAUTH" "$M_COOKIE" "$M_GET"; do
  case "$c" in 404|405) ;; *) finish 10 "/mcp does not look disabled by default (POST=$M_NOAUTH, POST+cookie=$M_COOKIE, GET=$M_GET; expected 404/405)" ;; esac
done
lap "auth enforced; /mcp default-disabled (POST unauth=$M_NOAUTH, POST cookie=$M_COOKIE, GET=$M_GET)"

# --- authenticated data operations ------------------------------------------
seed_fixture candidate "CI Cash" 1 ci-provider CI-SYNTHETIC-VALUE
[ "$(activity_count)" = 1 ] || finish 10 "created activity is not visible via search"
secret_matches ci-provider CI-SYNTHETIC-VALUE || finish 10 "stored secret cannot be read back"
KEY1=$(key_fingerprint "$NAME"); [ -n "$KEY1" ] || finish 10 "master key file missing after startup"
lap "account, activity and secret created and read back"

# --- restart persistence ------------------------------------------------------
docker restart "$NAME" >/dev/null || finish 20 "docker restart failed"
ci_wait_up candidate "$NAME"; ci_login candidate
[ "$(key_fingerprint "$NAME")" = "$KEY1" ] || finish 10 "master key changed across restart"
curl -s -m 10 -b "$COOKIES" "$BASE/accounts" | grep -q 'CI Cash' || finish 10 "account lost across restart"
[ "$(activity_count)" = 1 ] || finish 10 "activity lost across restart"
secret_matches ci-provider CI-SYNTHETIC-VALUE || finish 10 "secret unreadable after restart"
lap "state and master key persisted across restart"

docker stop "$NAME" >/dev/null 2>&1
echo "  stop exit code: $(docker inspect -f '{{.State.ExitCode}}' "$NAME") (informational; 143 is the accepted upstream behaviour)"
finish 0 "smoke passed on $NATIVE_ARCH"
