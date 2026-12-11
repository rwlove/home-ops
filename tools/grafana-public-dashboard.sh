#!/usr/bin/env bash
# grafana-public-dashboard.sh -- ensure the Grafana public share for the
# gpu-public dashboard exists, with its fixed uid and access token.
#
# The gpu-public dashboard is provisioned from Git
# (kubernetes/apps/observability/grafana/app/dashboard/), but a public share
# is a row in Grafana's database. The Home Assistant GPU panel embeds the
# share URL, so the share must come back with the SAME access token after a
# Grafana DB loss or restore. The token lives in 1Password, never in Git.
# Rerun this after any Grafana DB restore. It is idempotent:
#
#   share missing             -> create it (fixed uid + token from 1Password)
#   share present, disabled   -> re-enable it
#   share present, enabled    -> no change
#   share present, other token -> exit 1, no change (fix it by hand)
#
# Talks to Grafana through a short-lived `kubectl port-forward svc/grafana`,
# killed on exit. Grafana's anonymous org role is Admin, so no credential is
# sent; the port-forward is the access control. The token is read at runtime
# and is never printed.
#
# Usage: tools/grafana-public-dashboard.sh [--dry-run]
#        (or: just k8s grafana-public-dashboard [--dry-run])
#
# Env (optional):
#   GPU_PUBLIC_DASHBOARD_TOKEN_REF  1Password ref (default below)
#   GRAFANA_URL                     skip the port-forward and use this URL
#
# Exit codes: 0 = share present and enabled (or would be, with --dry-run);
#             1 = share present with a different token;
#             2 = precondition failed (dashboard missing, 1Password, API).
set -euo pipefail

DASHBOARD_UID=gpu-public
SHARE_UID=gpu-public-share
TOKEN_REF=${GPU_PUBLIC_DASHBOARD_TOKEN_REF:-op://kubernetes/grafana/GPU_PUBLIC_DASHBOARD_TOKEN}
NS=observability
LOCAL_PORT=13300

DRY_RUN=0
case "${1:-}" in
  --dry-run) DRY_RUN=1 ;;
  "") ;;
  *) sed -n '2,/^set -euo/p' "$0" | sed -E 's/^# ?//;/^set -euo/d' >&2; exit 2 ;;
esac

die() { echo "ERROR: $*" >&2; exit 2; }
command -v curl >/dev/null || die "curl not found"
command -v jq >/dev/null || die "jq not found"

TOKEN=$(op read "$TOKEN_REF" 2>/dev/null) || die "op read failed for $TOKEN_REF (signed in? item/field exists?)"
[[ $TOKEN =~ ^[0-9a-f]{32}$ ]] || die "token at $TOKEN_REF is not 32 lowercase hex chars"

pf=""
cleanup() { [[ -n $pf ]] && kill "$pf" 2>/dev/null || true; }
trap cleanup EXIT

if [[ -n ${GRAFANA_URL:-} ]]; then
  G=${GRAFANA_URL%/}
else
  kubectl -n "$NS" port-forward svc/grafana "$LOCAL_PORT:80" >/dev/null 2>&1 &
  pf=$!
  G=http://127.0.0.1:$LOCAL_PORT
  for _ in $(seq 1 50); do
    curl -s -m 2 -o /dev/null "$G/api/health" && break
    sleep 0.3
  done
fi

code=$(curl -s -m 15 -o /dev/null -w '%{http_code}' "$G/api/dashboards/uid/$DASHBOARD_UID") || true
[[ $code == 200 ]] || die "dashboard $DASHBOARD_UID not found (HTTP $code); is the provisioning ConfigMap loaded?"

resp=$(mktemp)
trap 'cleanup; rm -f "$resp"' EXIT
code=$(curl -s -m 15 -o "$resp" -w '%{http_code}' "$G/api/dashboards/uid/$DASHBOARD_UID/public-dashboards") || true

if [[ $code == 200 ]] && [[ -n $(jq -r '.uid // empty' "$resp") ]]; then
  if [[ $(jq -r '.accessToken' "$resp") != "$TOKEN" ]]; then
    echo "ERROR: share $(jq -r '.uid' "$resp") exists with a different access token than $TOKEN_REF." >&2
    echo "       The HA panel URL will not match. Delete the share in Grafana, then rerun." >&2
    exit 1
  fi
  if [[ $(jq -r '.isEnabled' "$resp") == true ]]; then
    echo "OK: share present and enabled; no change."
    exit 0
  fi
  if (( DRY_RUN )); then echo "DRY-RUN: share present but disabled; would re-enable."; exit 0; fi
  puid=$(jq -r '.uid' "$resp")
  code=$(jq -n '{isEnabled: true}' | curl -s -m 15 -o /dev/null -w '%{http_code}' -X PATCH \
    -H 'Content-Type: application/json' --data-binary @- \
    "$G/api/dashboards/uid/$DASHBOARD_UID/public-dashboards/$puid") || true
  [[ $code == 200 ]] || die "re-enable failed (HTTP $code)"
  echo "OK: share re-enabled."
  exit 0
fi

[[ $code == 200 || $code == 404 ]] || die "share lookup failed (HTTP $code)"

if (( DRY_RUN )); then echo "DRY-RUN: share missing; would create uid $SHARE_UID."; exit 0; fi
# The token reaches jq through its environment (env.TOK), not argv, so it
# never shows in the process list; curl reads the body from stdin.
code=$(TOK=$TOKEN jq -n --arg uid "$SHARE_UID" \
  '{uid: $uid, accessToken: env.TOK, isEnabled: true, share: "public", timeSelectionEnabled: true}' \
  | curl -s -m 15 -o /dev/null -w '%{http_code}' -X POST \
    -H 'Content-Type: application/json' --data-binary @- \
    "$G/api/dashboards/uid/$DASHBOARD_UID/public-dashboards") || true
[[ $code == 200 ]] || die "create failed (HTTP $code)"
echo "OK: share created (uid $SHARE_UID)."
