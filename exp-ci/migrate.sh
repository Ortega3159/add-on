#!/usr/bin/env bash
# usage: migrate.sh <old-tracker-dir> <new-tracker-dir>  : previous published wrapper -> candidate on one volume
. "$(dirname "$0")/lib.sh"; OLD=$1; NEW=$2; V=ci-mig-data; trap 'docker rm -f ci-mig >/dev/null 2>&1; docker volume rm $V >/dev/null 2>&1' EXIT
arch_check; build "$OLD" ci:old; build "$NEW" ci:new; lap "build old+new"
docker volume create $V >/dev/null; seed_opts ci:old $V
start ci-mig ci:old $V "$OLD"; login; lap "old started ($(base_ref "$OLD" | sed 's/.*://;s/@.*//'))"
ID=$(curl -s -b $CJ -XPOST $B/accounts -H "$J" -d '{"name":"Mig USD","accountType":"CASH","currency":"USD","isDefault":true,"isActive":true}' | python3 -c 'import sys,json;print(json.load(sys.stdin)["id"])')
for i in $(seq 1 40); do curl -s -b $CJ -XPOST $B/activities -H "$J" -d "{\"accountId\":\"$ID\",\"activityType\":\"DEPOSIT\",\"activityDate\":\"2026-03-$(printf %02d $((i%28+1)))T00:00:00Z\",\"currency\":\"USD\",\"amount\":\"$((i*10))\",\"notes\":\"m$i\"}" -o /dev/null; done
curl -s -b $CJ -XPOST $B/secrets -H "$J" -d '{"secretKey":"mig-provider","secret":"MIG-SYNTH"}' -o /dev/null
count(){ curl -s -b $CJ -XPOST $B/activities/search -H "$J" -d '{"page":0,"pageSize":1,"accountIdFilter":null}' | python3 -c 'import sys,json;print(json.load(sys.stdin)["meta"]["totalRowCount"])'; }
sleep 2; C1=$(count); K1=$(docker exec ci-mig sha256sum /data/.wf_secret_key | cut -c1-16); [ "$C1" = 40 ] || die INCONCLUSIVE 20 "fixture incomplete ($C1/40)"; lap "fixture ready ($C1 activities, 1 secret)"
docker stop ci-mig >/dev/null
start ci-mig ci:new $V "$NEW"; login; lap "candidate started on old data"
[ "$(count)" = "$C1" ] || die CANDIDATE 10 "activity count changed after migration"
curl -s -b $CJ $B/accounts | grep -q "Mig USD" || die CANDIDATE 10 "account missing after migration"
curl -s -b $CJ "$B/secrets?secretKey=mig-provider" | grep -q MIG-SYNTH || die CANDIDATE 10 "secret unreadable after migration"
[ "$(docker exec ci-mig sha256sum /data/.wf_secret_key | cut -c1-16)" = "$K1" ] || die CANDIDATE 10 "master key changed"
docker restart ci-mig >/dev/null; wait_up ci-mig; login; [ "$(count)" = "$C1" ] || die CANDIDATE 10 "data lost after post-migration restart"
lap "verified"; echo "  pre-migration snapshots: $(docker exec ci-mig sh -c 'ls /data/wealthfolio/profiles/*/backups 2>/dev/null | wc -l')"; echo GATE_RESULT=PASS
