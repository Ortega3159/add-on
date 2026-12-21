#!/usr/bin/env bash
# Upgrade validation: the migration origin (a previously published wrapper)
# writes synthetic data, then the candidate starts on the same volume.
#   migrate.sh --candidate DIR --origin DIR [--origin-id ID] [--origin-sha SHA]
#              [--candidate-id ID] [--candidate-sha SHA] [--require-version-bump]
# The origin is chosen by the caller (never inferred here): for automatic
# upstream updates it is the candidate's base commit; for manual development it
# is the published main revision. Downgrades are not attempted.
. "$(dirname "${BASH_SOURCE[0]}")/lib.sh"
ci_init migrate
ci_parse "$@"
ci_need_dir candidate "$CAND"
ci_need_dir origin "$ORIGIN"
ci_require_docker
ci_arch_check
require_lf "$CAND"
describe_tracker candidate candidate "$CAND" "$CAND_ID" "$CAND_SHA"
describe_tracker origin origin "$ORIGIN" "$ORIGIN_ID" "$ORIGIN_SHA"
CVER=$(tracker_version candidate "$CAND"); OVER=$(tracker_version origin "$ORIGIN")
[ -n "$CVER" ] || finish 10 "candidate config.yml has no parsable version"
[ -n "$OVER" ] || finish 20 "origin config.yml has no parsable version"

# --- version relationship ----------------------------------------------------
if [ "$CVER" != "$OVER" ] && [ "$(printf '%s\n%s\n' "$OVER" "$CVER" | sort -V | head -1)" = "$CVER" ]; then
  finish 20 "candidate $CVER is older than origin $OVER; downgrades are not tested (bring the branch up to date first)"
fi
TRACKER_SAME=1
for f in Dockerfile config.yml run.sh apparmor.txt; do
  cmp -s <(src_text origin "$ORIGIN" "$f") <(src_text candidate "$CAND" "$f") || TRACKER_SAME=0
done
if [ "$CVER" = "$OVER" ]; then
  if [ "$TRACKER_SAME" = 1 ]; then
    echo "  note: candidate is identical to the origin (restart-only upgrade path)"
  elif [ "$REQUIRE_BUMP" = 1 ]; then
    finish 10 "tracker content changed but wrapper version is still $OVER; a release candidate needs a version bump"
  else
    echo "  note: same wrapper version ($CVER) with changed tracker files: an intermediate development state, NOT release-eligible"
  fi
fi

# --- build both wrappers (each with its own pinned upstream digest) ----------
ci_build origin "$ORIGIN" origin "$OVER";       OIMG=$BUILT_IMAGE
ci_build candidate "$CAND" candidate "$CVER";   CIMG=$BUILT_IMAGE
lap "built origin and candidate"
ci_volume data; VOL=$CI_VOL
ci_seed_options "$OIMG" "$VOL"

# --- origin writes the fixture -----------------------------------------------
ci_start origin origin "$OIMG" "$VOL" "$ORIGIN"; ONAME=$CI_CNAME
ci_login origin
seed_fixture origin "Migration USD" 40 mig-provider MIG-SYNTHETIC-VALUE
sleep 2
N1=$(activity_count); [ "$N1" = 40 ] || finish 20 "origin fixture incomplete ($N1 of 40 activities visible)"
KEY1=$(key_fingerprint "$ONAME"); [ -n "$KEY1" ] || finish 20 "origin did not create a master key"
docker stop "$ONAME" >/dev/null 2>&1
lap "origin fixture written (1 account, 40 activities, 1 secret) and stopped"

# --- candidate starts on the same data ----------------------------------------
ci_start candidate candidate "$CIMG" "$VOL" "$CAND"; CNAME=$CI_CNAME
ci_login candidate
verify_data() { # PHASE
  [ "$(activity_count)" = 40 ] || finish 10 "$1: activity count is not 40 (got $(activity_count))"
  curl -s -m 10 -b "$COOKIES" "$BASE/accounts" | grep -q 'Migration USD' || finish 10 "$1: account missing"
  secret_matches mig-provider MIG-SYNTHETIC-VALUE || finish 10 "$1: secret unreadable"
  [ "$(key_fingerprint "$CNAME")" = "$KEY1" ] || finish 10 "$1: master key changed"
}
verify_data "after upgrade"
lap "candidate preserved data and key"
docker restart "$CNAME" >/dev/null || finish 20 "docker restart failed"
ci_wait_up candidate "$CNAME"; ci_login candidate
verify_data "after post-upgrade restart"
echo "  pre-upgrade snapshots on the volume (informational): $(docker exec "$CNAME" sh -c 'ls -d /data/wealthfolio/profiles/*/backups/* 2>/dev/null | wc -l')"
lap "persistence verified after restart"
docker stop "$CNAME" >/dev/null 2>&1
finish 0 "migration $OVER -> $CVER preserved all synthetic data on $NATIVE_ARCH"
