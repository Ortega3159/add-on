#!/usr/bin/env bash
# usage: smoke.sh <tracker-dir> <tag>   (FAULT=noauth-upstream|nodata for negative controls)
. "$(dirname "$0")/lib.sh"; D=$1; TAG=$2; N=ci-$TAG; V=ci-$TAG-data; trap 'docker rm -f $N >/dev/null 2>&1; docker volume rm $V >/dev/null 2>&1' EXIT
arch_check; build "$D" ci:$TAG; lap build
docker volume create $V >/dev/null; seed_opts ci:$TAG $V
[ "$(docker image inspect -f '{{.Os}}/{{.Architecture}} {{.Config.User}} {{json .Config.Cmd}}' ci:$TAG)" = "linux/$(docker info --format '{{.Architecture}}' | sed 's/x86_64/amd64/;s/aarch64/arm64/') root [\"/run.sh\"]" ] || die CANDIDATE 10 "image contract"
start $N ci:$TAG $V "$D"; lap "healthz"
[ "$(code $B/accounts)" = 401 ] || die CANDIDATE 10 "unauthenticated /accounts not 401"
[ "$(code -XPOST $B/auth/login -H "$J" -d '{"password":"wrong"}')" = 401 ] || die CANDIDATE 10 "wrong password not 401"
[ "$(code -XPOST $B/mcp -H "$J" -d '{}')" != 200 ] || die CANDIDATE 10 "/mcp reachable by default"
login
ID=$(curl -s -b $CJ -XPOST $B/accounts -H "$J" -d '{"name":"CI Cash","accountType":"CASH","currency":"USD","isDefault":true,"isActive":true}' | python3 -c 'import sys,json;print(json.load(sys.stdin)["id"])' 2>/dev/null) || die CANDIDATE 10 "create account"
[ "$(code -b $CJ -XPOST $B/activities -H "$J" -d "{\"accountId\":\"$ID\",\"activityType\":\"DEPOSIT\",\"activityDate\":\"2026-03-01T00:00:00Z\",\"currency\":\"USD\",\"amount\":\"10\",\"notes\":\"ci\"}")" = 200 ] || die CANDIDATE 10 "create activity"
case "$(code -b $CJ -XPOST $B/secrets -H "$J" -d '{"secretKey":"ci-provider","secret":"CI-SYNTH"}')" in 2??) ;; *) false;; esac || die CANDIDATE 10 "store secret"
lap "auth+data+secret"
K1=$(docker exec $N sha256sum /data/.wf_secret_key | cut -c1-16)
docker restart $N >/dev/null; wait_up $N; login
[ "$(docker exec $N sha256sum /data/.wf_secret_key | cut -c1-16)" = "$K1" ] || die CANDIDATE 10 "master key changed"
curl -s -b $CJ $B/accounts | grep -q "CI Cash" || die CANDIDATE 10 "account lost after restart"
curl -s -b $CJ "$B/secrets?secretKey=ci-provider" | grep -q "CI-SYNTH" || die CANDIDATE 10 "secret unreadable after restart"
lap "restart persistence"; docker stop $N >/dev/null; echo "  stop exit=$(docker inspect -f '{{.State.ExitCode}}' $N) (informational)"; lap done; echo GATE_RESULT=PASS
