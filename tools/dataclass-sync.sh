#!/usr/bin/env bash
# dataclass-sync.sh -- push the restricted-name list from its one source to
# the copies that cannot read 1Password themselves, and check count parity.
#
# Source of truth: the 1Password item `data-classification`, field
# `restricted_app_names` (`|`/newline entries, `#` comments, `re:` regexes;
# parser in tools/lint-data-classification.py). Consumers:
#
#   pr-mcp pre-post filter    ExternalSecret pr-mcp-restricted-names (direct)
#   Windmill restricted-name  ExternalSecret windmill-workflows -> worker env
#     audit                   DATACLASS_APP_NAMES (direct)
#   CI scrub                  repo secret RESTRICTED_APP_NAMES     <- this script
#                             repo var RESTRICTED_APP_NAMES_COUNT  <- this script
#   local pre-commit          ~/.config/home-ops/data-classification-names
#                                                                  <- this script
#
# Sync (default): validate the list and scan this checkout with it (a list
# that would fail CI on main is refused), then set the repo secret, the count
# variable and the local file. --check: compare entry counts only, change
# nothing; it also reports the pr-mcp skipped-entry count from Prometheus
# (expected 0; a skipped malformed `re:` entry is not enforced). Names are never printed: values travel through env and stdin only.
#
# Usage: tools/dataclass-sync.sh [--check|--dry-run]
#        (or: just k8s dataclass-sync [--check|--dry-run])
#
# Env (optional):
#   DATACLASS_NAMES_REF  1Password ref (default below)
#   GH_REPO              repo holding the secret (default rwlove/home-ops)
#
# Exit codes: 0 = synced / in parity; 1 = --check found drift;
#             2 = precondition failed (1Password, gh, invalid list, scan hit).
set -euo pipefail

REF=${DATACLASS_NAMES_REF:-op://Kubernetes/data-classification/restricted_app_names}
REPO=${GH_REPO:-rwlove/home-ops}
LOCAL_FILE="${XDG_CONFIG_HOME:-$HOME/.config}/home-ops/data-classification-names"
PROM_PATH=/api/v1/namespaces/observability/services/kube-prometheus-stack-prometheus:9090/proxy/api/v1/query
LINT="$(cd "$(dirname "$0")" && pwd)/lint-data-classification.py"

MODE=sync
case "${1:-}" in
  --check) MODE=check ;;
  --dry-run) MODE=dry-run ;;
  "") ;;
  *) sed -n '2,/^set -euo/p' "$0" | sed -E 's/^# ?//;/^set -euo/d' >&2; exit 2 ;;
esac

die() { echo "ERROR: $*" >&2; exit 2; }
command -v op >/dev/null || die "op not found"
command -v gh >/dev/null || die "gh not found"

# Entry count with the lint parser's rules (comments and blanks skipped).
count() { python3 -I -c 'import sys
n=0
for l in sys.stdin.read().splitlines():
    l=l.strip()
    if l and not l.startswith("#"): n+=sum(1 for p in l.split("|") if p.strip())
print(n)'; }

LIST=$(op read "$REF" 2>/dev/null) || die "op read failed for $REF (signed in? item/field exists?)"
SRC_N=$(printf '%s' "$LIST" | count)
[[ $SRC_N -gt 0 ]] || die "$REF is empty"

if [[ $MODE == check ]]; then
  drift=0
  report() { # name value
    local mark=ok
    [[ $2 == "$SRC_N" ]] || { mark=DRIFT; drift=1; }
    printf '  %-34s %-6s %s\n' "$1" "$2" "$mark"
  }
  echo "1Password ($REF): $SRC_N entries"
  report "repo var RESTRICTED_APP_NAMES_COUNT" "$(gh variable get RESTRICTED_APP_NAMES_COUNT -R "$REPO" 2>/dev/null || echo unset)"
  report "local file" "$( [[ -r $LOCAL_FILE ]] && count <"$LOCAL_FILE" || echo missing)"
  report "pr-mcp filter (loaded entries)" "$(kubectl get --raw "$PROM_PATH?query=max(prmcp_restricted_filter_entries)" 2>/dev/null \
    | jq -r '.data.result[0].value[1] // "no-data"' 2>/dev/null || echo unreachable)"
  # Malformed `re:` entries pr-mcp skipped at start (not enforced). Expected 0.
  # no-data = the pr-mcp image that exports the gauge has not shipped yet or
  # Prometheus has no series: informational, not drift.
  skipped=$(kubectl get --raw "$PROM_PATH?query=max(prmcp_restricted_filter_skipped)" 2>/dev/null \
    | jq -r '.data.result[0].value[1] // "no-data"' 2>/dev/null || echo unreachable)
  case $skipped in
    0) mark=ok ;;
    no-data | unreachable) mark=n/a ;;
    *) mark=DRIFT; drift=1 ;;
  esac
  printf '  %-34s %-6s %s\n' "pr-mcp filter (skipped entries)" "$skipped" "$mark"
  echo "  (Windmill restricted-name-audit returns its loaded entry count in each run's result.)"
  exit $drift
fi

# Validate the list with the CI parser and scan this checkout with it, so a
# push can never turn CI red on main. Output is path:line only, never names.
DATACLASS_APP_NAMES="$LIST" DATACLASS_APP_NAMES_COUNT="$SRC_N" GITHUB_ACTIONS=true \
  "$LINT" files >&2 || die "the 1Password list fails the CI scan of this checkout (fix the hits above, or the list, first)"

if [[ $MODE == dry-run ]]; then
  echo "dry-run: would set $REPO secret RESTRICTED_APP_NAMES ($SRC_N entries), variable RESTRICTED_APP_NAMES_COUNT=$SRC_N, and $LOCAL_FILE"
  exit 0
fi

printf '%s\n' "$LIST" | gh secret set RESTRICTED_APP_NAMES -R "$REPO" >/dev/null || die "gh secret set failed"
gh variable set RESTRICTED_APP_NAMES_COUNT -R "$REPO" --body "$SRC_N" >/dev/null || die "gh variable set failed"
mkdir -p "$(dirname "$LOCAL_FILE")"
tmp=$(umask 077 && mktemp "$LOCAL_FILE.XXXXXX")
printf '%s\n' "$LIST" >"$tmp" && mv -f "$tmp" "$LOCAL_FILE"
echo "synced $SRC_N entries: $REPO secret + count variable, $LOCAL_FILE"
