# Shared helpers. Exit codes: 0 pass | 10 candidate incompatible (assertion/build/startup) | 20 harness/inconclusive | 30 transient infrastructure | 31 upstream artifact confirmed missing/incompatible | 32 registry access/auth/rate-limit (artifact status unknown) | 40 unsupported runner
set -u
CI_DIR=$(dirname "$(readlink -f "${BASH_SOURCE[0]}")"); PW='labpass-synthetic'; PHC=$(cat "$CI_DIR/phc.txt")
T0=$(date +%s.%N); lap(){ printf '  [%6.1fs] %s\n' "$(echo "$(date +%s.%N)-$T0"|bc)" "$*"; }
die(){ echo "GATE_RESULT=$1 reason=$3"; exit "$2"; }   # die NAME CODE reason
J='content-type: application/json'
arch_check(){ [ "$(docker info --format '{{.Architecture}}')" = "$(uname -m)" ] || die UNSUPPORTED 40 "docker arch != host arch (emulation?)"; }
# environment block of the wrapper contract, taken from config.yml (CR-stripped)
env_args(){ tr -d '\r' < "$1/config.yml" | awk '/^environment:/{f=1;next} /^[^ ]/{f=0} f&&NF{gsub(/"/,"");sub(/^ +/,"");sub(/: */,"=");print "-e\n" $0}'; }
base_ref(){ tr -d '\r' < "$1/Dockerfile" | awk -F'[= ]' '/^ARG WEALTHFOLIO_VERSION=/{v=$3} /^ARG WEALTHFOLIO_DIGEST=/{d=$3} END{print "ghcr.io/wealthfolio/wealthfolio:" v "@" d}'; }
pull_base(){ ref=$(base_ref "$1"); case "$ref" in *:@*|*:|*@) die INCONCLUSIVE 20 "cannot derive upstream ref from $1/Dockerfile";; esac
  for i in 1 2 3; do docker pull -q "$ref" >/dev/null 2>"$CI_DIR/pull.err" && return 0
    # permanent: the registry answered and says the artifact does not exist / is not allowed. transient: no answer or 5xx/429/timeouts.
    if grep -qiE 'manifest unknown|not found|name unknown|invalid reference' "$CI_DIR/pull.err"; then tail -1 "$CI_DIR/pull.err"; die UPSTREAM_ARTIFACT_MISSING 31 "registry confirms $ref does not exist"; fi
    if grep -qiE 'no matching manifest' "$CI_DIR/pull.err"; then tail -1 "$CI_DIR/pull.err"; die UPSTREAM_ARTIFACT_INCOMPATIBLE 31 "$ref has no manifest for this platform"; fi
    if grep -qiE 'denied|unauthorized|forbidden|toomanyrequests' "$CI_DIR/pull.err"; then tail -1 "$CI_DIR/pull.err"; die REGISTRY_ACCESS 32 "registry access/authentication/rate-limit failure; says nothing about the artifact"; fi
    sleep $((i*5)); done
  tail -1 "$CI_DIR/pull.err"; die INFRA_TRANSIENT 30 "pull $ref failed 3x without a definitive registry answer"; }
build(){ # dir tag
  pull_base "$1"; docker build -q --no-cache --build-arg BUILD_VERSION=ci --build-arg BUILD_ARCH=$(case $(uname -m) in x86_64) echo amd64;; *) echo aarch64;; esac) -t "$2" "$1" >/dev/null 2>"$CI_DIR/build.err" || { tail -3 "$CI_DIR/build.err"; die CANDIDATE 10 "build failed"; }; }
seed_opts(){ docker run --rm -v "$2":/data --entrypoint sh "$1" -c "printf '{\"auth_password_hash\":\"%s\",\"cors_allow_origins\":\"http://127.0.0.1:8088\",\"auth_token_ttl_minutes\":60}' '$PHC' > /data/options.json" || die INFRA 30 "seed options"; }
start(){ # name image vol cfgdir [extra -e k=v]
  n=$1; img=$2; vol=$3; cfg=$4; shift 4; docker rm -f "$n" >/dev/null 2>&1
  mapfile -t EA < <(env_args "$cfg"); docker run -d --name "$n" --init --tmpfs /tmp -p 127.0.0.1::8088 -v "$vol":/data "${EA[@]}" "$@" "$img" >/dev/null || die INFRA 30 "docker run"
  wait_up "$n"; }
wait_up(){ n=$1; for i in $(seq 120); do P=$(docker port "$n" 8088/tcp | head -1 | sed 's/.*://'); B=http://127.0.0.1:$P/api/v1; curl -sf -m1 "$B/healthz" >/dev/null && return 0; [ "$(docker inspect -f '{{.State.Running}}' "$n")" = true ] || { docker logs "$n" 2>&1 | tail -3; die CANDIDATE 10 "container exited $(docker inspect -f '{{.State.ExitCode}}' "$n") during startup"; }; sleep 0.5; done; die CANDIDATE 10 "health timeout 60s"; }
code(){ curl -s -m5 -o /dev/null -w '%{http_code}' "$@"; }
login(){ CJ=$(mktemp); [ "$(code -c "$CJ" -XPOST $B/auth/login -H "$J" -d "{\"password\":\"$PW\"}")" = 200 ] || die CANDIDATE 10 "login failed"; }
