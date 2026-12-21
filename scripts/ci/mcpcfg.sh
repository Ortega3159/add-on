#!/usr/bin/env bash
# Wrapper-change regression: the mcp_enabled option (not part of the default
# per-update validation; smoke.sh already proves the default-disabled state).
#   mcpcfg.sh --candidate DIR [--arch native|amd64|arm64]
# Runs the REAL run.sh of the candidate image with synthetic options and data.
# Contracts used are the ones measured on upstream v3.14.0:
#   POST /api/v1/agent-access/tokens (session cookie) -> {"token":"wfp_..."}
#   POST /mcp with "Authorization: Bearer <token>" and an initialize request.
#   Disabled: /mcp has no route (404/405). Enabled: 401 without a valid token.
. "$(dirname "${BASH_SOURCE[0]}")/lib.sh"
ci_init mcpcfg
ci_parse "$@"
ci_need_dir candidate "$CAND"
ci_require_docker
ci_arch_check
require_lf "$CAND"
describe_tracker candidate candidate "$CAND" "$CAND_ID" "$CAND_SHA"
VER=$(tracker_version candidate "$CAND")
[ -n "$VER" ] || finish 10 "config.yml has no parsable version"

# --- static contract of the configuration -----------------------------------
grep -q '^  mcp_enabled: false$' "$CAND/config.yml" || finish 10 "config.yml: options.mcp_enabled must default to false"
grep -q '^  mcp_enabled: bool$'  "$CAND/config.yml" || finish 10 "config.yml: schema.mcp_enabled must be bool"
grep -q 'WF_MCP_ENABLED' "$CAND/config.yml" && finish 10 "config.yml must not set WF_MCP_ENABLED statically; run.sh is the only source"
[ -f "$CAND/translations/en.yaml" ] || finish 10 "translations/en.yaml is missing"
grep -q '^  mcp_enabled:$' "$CAND/translations/en.yaml" || finish 10 "translations/en.yaml does not describe mcp_enabled"
lap "config contract: option, schema, no static WF_MCP_ENABLED, translation"

ci_build candidate "$CAND" candidate "$VER"; lap "image built (no cache)"
IMG=$BUILT_IMAGE
ci_volume data; VOL=$CI_VOL
ROOT=""

set_options() { # JSON-VALUE|__absent__  : rewrites options.json on the volume
  local extra=${1:-__absent__}
  CI_OPTIONS=()
  # shellcheck disable=SC2034  # consumed by ci_seed_options in lib.sh
  [ "$extra" = __absent__ ] || CI_OPTIONS=("mcp_enabled=$extra")
  ci_seed_options "$IMG" "$VOL"
}

# up [docker-run args...] : (re)create the app container on the shared volume.
up() {
  docker rm -f "$CI_RUN-app" >/dev/null 2>&1 || true
  ci_start candidate app "$IMG" "$VOL" "$CAND" "$@"
  NAME=$CI_CNAME; ROOT=${BASE%/api/v1}
}

mcp_state() { # -> "noauth cookie get" status codes
  printf '%s %s %s' \
    "$(http_code -XPOST "$ROOT/mcp" -H "$JSON" -d '{}')" \
    "$(http_code -b "$COOKIES" -XPOST "$ROOT/mcp" -H "$JSON" -d '{}')" \
    "$(http_code "$ROOT/mcp")"
}

expect_disabled() { # LABEL
  local s c; ci_login candidate; s=$(mcp_state)
  for c in $s; do case "$c" in 404|405) ;; *) finish 10 "$1: /mcp is not disabled (statuses: $s)" ;; esac; done
  docker logs "$NAME" 2>&1 | grep -q 'MCP endpoint: disabled' || finish 10 "$1: effective state was not logged as disabled"
  lap "$1: disabled ($s)"
}

expect_enabled() { # LABEL
  local s; ci_login candidate; s=$(mcp_state)
  [ "$s" = "401 401 401" ] || finish 10 "$1: enabled endpoint must answer 401 without a token or with a session cookie only (got: $s)"
  docker logs "$NAME" 2>&1 | grep -q 'MCP endpoint: enabled' || finish 10 "$1: effective state was not logged as enabled"
  lap "$1: enabled; 401 without token, 401 with session cookie only"
}

expect_no_warning() { docker logs "$NAME" 2>&1 | grep -q 'WARNING' && finish 10 "$1: unexpected warning in the log"; return 0; }

# --- absent option (an existing installation) --------------------------------
set_options __absent__; up; expect_disabled "option absent"; expect_no_warning "option absent"
# Ordinary authenticated REST operations and a stored secret, kept for later modes.
seed_fixture candidate "MCP Cfg Cash" 1 ci-provider CI-SYNTHETIC-VALUE
[ "$(activity_count)" = 1 ] || finish 10 "REST activity not visible in the default mode"
KEY1=$(key_fingerprint "$NAME")

# --- explicit false, with a conflicting inherited environment ----------------
set_options false; up; expect_disabled "explicit false"; expect_no_warning "explicit false"
up -e WF_MCP_ENABLED=true; expect_disabled "false option beats inherited WF_MCP_ENABLED=true"

# --- invalid types: disabled + warning that never prints the value -----------
for v in '"true"' '"false"' '"SENTINEL-MCP-VALUE"' null 1 0 '{"a":1}' '[true]'; do
  set_options "$v"; up
  expect_disabled "invalid type $v"
  docker logs "$NAME" 2>&1 | grep -q 'WARNING: mcp_enabled must be a JSON boolean' || finish 10 "invalid type $v: no warning logged"
  docker logs "$NAME" 2>&1 | grep -q 'SENTINEL-MCP-VALUE' && finish 10 "the supplied value was printed in the log"
done

# --- explicit true ------------------------------------------------------------
set_options true; up; expect_enabled "explicit true"; expect_no_warning "explicit true"
up -e WF_MCP_ENABLED=false; expect_enabled "true option beats inherited WF_MCP_ENABLED=false"
ci_login candidate
api_post candidate /agent-access/tokens '{"name":"ci-synthetic","scopes":["accounts:read"]}' "synthetic token creation"
TOKEN=$(printf '%s' "$API_BODY" | jq -er .token) || finish 10 "token creation returned no token"
INIT='{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"ci","version":"1"}}}'
mcp_init() { curl -s -m 15 -o "$CI_TMP/mcp.body" -D "$CI_TMP/mcp.hdr" -w '%{http_code}' -XPOST "$ROOT/mcp" -H "$JSON" -H 'Accept: application/json, text/event-stream' -H "Authorization: Bearer $1" -d "$INIT"; }
[ "$(mcp_init "$TOKEN")" = 200 ] || finish 10 "initialize with a valid synthetic token did not succeed"
grep -qi '^mcp-session-id:' "$CI_TMP/mcp.hdr" || finish 10 "initialize returned no MCP session"
[ "$(mcp_init "wfp_not-a-real-token")" = 401 ] || finish 10 "an invalid token was not rejected with 401"
curl -s -m 10 -b "$COOKIES" "$BASE/accounts" | grep -q 'MCP Cfg Cash' || finish 10 "ordinary REST operation failed in enabled mode"
lap "valid synthetic token initializes; invalid token 401; REST works while enabled"

# --- disable again, then re-enable on the same persistent data ----------------
set_options false; up; expect_disabled "disabled again"
[ "$(key_fingerprint "$NAME")" = "$KEY1" ] || finish 10 "master key changed while toggling MCP"
curl -s -m 10 -b "$COOKIES" "$BASE/accounts" | grep -q 'MCP Cfg Cash' || finish 10 "REST data lost while disabled"
secret_matches ci-provider CI-SYNTHETIC-VALUE || finish 10 "stored secret unreadable after toggling"
set_options true; up; expect_enabled "re-enabled"
[ "$(mcp_init "$TOKEN")" = 200 ] || finish 10 "a non-revoked token stopped working after disable/re-enable"
lap "previously created token still valid after disable and re-enable on the same data"
docker logs "$NAME" 2>&1 | grep -qF "$TOKEN" && finish 10 "the token appears in the container log"

finish 0 "mcp_enabled behaves as specified on $NATIVE_ARCH"
