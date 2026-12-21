#!/usr/bin/env bash
# Static candidate validation (no containers, no kernel AppArmor support needed):
#   static.sh --candidate DIR
#   - committed wrapper sources are LF (CR is rejected, never normalised away)
#   - run.sh parses as POSIX sh
#   - identity fields (wrapper version, upstream version, digest) are well formed
#   - the AppArmor profile compiles with the installed parser (raw file)
. "$(dirname "${BASH_SOURCE[0]}")/lib.sh"
ci_init static
ci_parse "$@"
ci_need_dir candidate "$CAND"
require_lf "$CAND"
lap "wrapper sources are LF"

sh -n "$CAND/run.sh" 2>"$CI_TMP/sh.err" || { cat "$CI_TMP/sh.err"; finish 10 "run.sh has a shell syntax error"; }

VER=$(tracker_version candidate "$CAND")
UP=$(dockerfile_arg candidate "$CAND" WEALTHFOLIO_VERSION)
DIG=$(dockerfile_arg candidate "$CAND" WEALTHFOLIO_DIGEST)
printf '%s' "$VER" | grep -Eq '^[0-9]+\.[0-9]+\.[0-9]+-[0-9]+$' || finish 10 "wrapper version '$VER' is not <upstream>-<revision>"
printf '%s' "$UP"  | grep -Eq '^[0-9]+\.[0-9]+\.[0-9]+$'       || finish 10 "upstream version '$UP' is malformed"
printf '%s' "$DIG" | grep -Eq '^sha256:[0-9a-f]{64}$'           || finish 10 "upstream digest '$DIG' is malformed"
[ "${VER%-*}" = "$UP" ] || finish 10 "wrapper version $VER does not match upstream $UP"
lap "identity: wrapper=$VER upstream=$UP digest=${DIG:0:19}…"

command -v apparmor_parser >/dev/null 2>&1 || finish 40 "apparmor_parser is not installed; profile syntax was NOT validated"
echo "  parser: $(apparmor_parser --version | head -1)"
apparmor_parser -QK -p "$CAND/apparmor.txt" >/dev/null 2>"$CI_TMP/aa.err" \
  || { grep -v 'Cache read/write disabled' "$CI_TMP/aa.err" | head -5; finish 10 "AppArmor profile does not compile"; }
HASH=$(apparmor_parser -QK -S "$CAND/apparmor.txt" 2>/dev/null | sha256sum | cut -c1-16)
lap "AppArmor profile compiles (compiled-profile fingerprint $HASH)"
finish 0 "static checks passed"
