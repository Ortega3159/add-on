#!/usr/bin/env bash
# Each deliberately broken candidate must fail with the expected gate class. usage: negatives.sh [tracker-dir]
H=$(dirname "$(readlink -f "$0")"); T=${1:-tracker}; W=$(mktemp -d); rc=0
mk(){ mkdir -p "$W/$1"; for f in Dockerfile config.yml run.sh apparmor.txt; do tr -d '\r' < "$T/$f" > "$W/$1/$f"; done; }
mk layout; sed -i 's#/app/dist #/app/dist-gone #' "$W/layout/Dockerfile"
mk persist; sed -i 's#WF_DB_PATH: "/data/wealthfolio/wealthfolio.db"#WF_DB_PATH: "/tmp/wealthfolio.db"#' "$W/persist/config.yml"
mk noauth;  sed -i 's#WF_AUTH_REQUIRED: "true"#WF_AUTH_REQUIRED: "false"#' "$W/noauth/config.yml"; sed -i 's#^export WF_AUTH_PASSWORD_HASH=.*#unset WF_AUTH_PASSWORD_HASH#' "$W/noauth/run.sh"
mk badref;  sed -i -E 's#sha256:[0-9a-f]{64}#sha256:0000000000000000000000000000000000000000000000000000000000000000#' "$W/badref/Dockerfile"
for spec in layout:10 persist:10 noauth:10 badref:31; do v=${spec%%:*}; want=${spec##*:}
  bash "$H/smoke.sh" "$W/$v" n$v >"$W/$v.log" 2>&1; got=$?; echo "negative[$v]: expected=$want got=$got  $(grep -h GATE_RESULT "$W/$v.log")"; [ "$got" = "$want" ] || rc=1; done
exit $rc
