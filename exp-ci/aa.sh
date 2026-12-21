#!/usr/bin/env bash
# AppArmor feasibility: parse / load / assign / transition / legit ops / forbidden op / audit detection. usage: aa.sh <tracker-dir>
. "$(dirname "$0")/lib.sh"; D=$1; N=ci-aa; V=ci-aa-data; LFP=${RUNNER_TEMP:-/tmp}/wealthfolio.apparmor
trap 'docker rm -f $N >/dev/null 2>&1; docker volume rm $V >/dev/null 2>&1; sudo apparmor_parser -R "$LFP" >/dev/null 2>&1' EXIT
arch_check
[ "$(cat /sys/module/apparmor/parameters/enabled 2>/dev/null)" = Y ] || die UNSUPPORTED 40 "AppArmor not enabled in kernel"
docker info --format '{{json .SecurityOptions}}' | grep -q apparmor || die UNSUPPORTED 40 "docker has no apparmor support"
echo "parser: $(apparmor_parser --version | head -1)"
echo "[1] syntax on ORIGINAL source (CRLF as committed):"; apparmor_parser -QK -p "$D/apparmor.txt" >/dev/null 2>&1 && echo "  accepted" || echo "  REJECTED (informational)"
tr -d '\r' < "$D/apparmor.txt" > "$LFP"
echo "[2] syntax on LF copy:"; apparmor_parser -QK -p "$LFP" >/dev/null 2>"$CI_DIR/p.err" && echo "  accepted" || { cat "$CI_DIR/p.err"; die CANDIDATE 10 "profile does not compile"; }
echo "[3] load (enforce):"; sudo apparmor_parser -r -W "$LFP" || die CANDIDATE 10 "profile load failed"
sudo aa-status | grep -E 'wealthfolio($|//wealthfolio-server$)' ; sudo aa-status | grep -q 'wealthfolio' || die CANDIDATE 10 "profile not listed after load"
denials(){ { sudo dmesg --color=never 2>/dev/null; sudo journalctl -k --no-pager 2>/dev/null; } | grep 'apparmor="DENIED"' | grep -E 'profile="wealthfolio(//wealthfolio-server)?"' | sort -u; }
BEFORE=$(denials | wc -l)
build "$D" ci:aa; docker volume create $V >/dev/null; seed_opts ci:aa $V
start $N ci:aa $V "$D" --security-opt apparmor=wealthfolio
echo "[4] assignment: $(docker inspect -f '{{.AppArmorProfile}}' $N)"; [ "$(docker inspect -f '{{.AppArmorProfile}}' $N)" = wealthfolio ] || die CANDIDATE 10 "container not assigned the profile"
PID=$(docker top $N -eo pid,args | awk '/\/usr\/local\/bin\/wealthfolio-server/{print $1; exit}'); CUR=$(sudo cat /proc/$PID/attr/current)
echo "[5] server process domain: $CUR"; [ "$CUR" = "wealthfolio//wealthfolio-server (enforce)" ] || die CANDIDATE 10 "server not in child profile enforce mode"
echo "[6] legitimate operations under enforcement"
login; ID=$(curl -s -b $CJ -XPOST $B/accounts -H "$J" -d '{"name":"AA","accountType":"CASH","currency":"USD","isDefault":true,"isActive":true}' | python3 -c 'import sys,json;print(json.load(sys.stdin)["id"])')
[ "$(code -b $CJ -XPOST $B/activities -H "$J" -d "{\"accountId\":\"$ID\",\"activityType\":\"DEPOSIT\",\"activityDate\":\"2026-03-01T00:00:00Z\",\"currency\":\"USD\",\"amount\":\"5\",\"notes\":\"aa\"}")" = 200 ] || die CANDIDATE 10 "activity create denied/failed under profile"
docker restart $N >/dev/null; wait_up $N; login; curl -s -b $CJ $B/accounts | grep -q '"AA"' || die CANDIDATE 10 "data lost under profile"
sleep 1; AFTER=$(denials | wc -l); echo "  denials attributable to legitimate ops: $((AFTER-BEFORE))"; denials | grep -o 'name="[^"]*"' | sort | uniq -c
echo "[7] negative control (scan must observe a deliberate denial)"
if docker exec $N sh -c 'touch /root/aa-negctl' 2>/dev/null; then die CANDIDATE 10 "forbidden write succeeded - profile not enforcing"; fi
for i in 1 2 3 4 5; do sleep 1; [ "$(denials | grep -c 'name="/root/aa-negctl"')" -ge 1 ] && break; done
[ "$(denials | grep -c 'name="/root/aa-negctl"')" -ge 1 ] || die INCONCLUSIVE 20 "forbidden op denied but audit scan could not observe it (dmesg/journal)"
echo "  deliberate denial observed by scan; generating profile(s) in the record:"; denials | grep "name=\"/root/aa-negctl\"" | grep -o 'profile="[^"]*"' | sort | uniq -c; echo "  (server process subprofile, from /proc attr/current, was: $CUR)"
echo "[8] info only: outbound HTTPS (check-update; external dependency, non-gating)"; curl -s -m20 -b $CJ -o /dev/null -w '  check-update=%{http_code}\n' $B/app/check-update; sleep 1; denials | grep -o 'name="[^"]*"' | grep -v aa-negctl | sort | uniq -c
echo GATE_RESULT=PASS
