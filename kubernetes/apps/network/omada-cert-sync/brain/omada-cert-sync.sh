#!/usr/bin/env bash
#
# omada-cert-sync.sh — pull the cluster's Let's Encrypt wildcard cert
# onto brain's Omada controller, restart Omada only when the cert
# actually changed. Brain-initiated (Pull); the cluster is a passive
# source. Designed to be a no-op on every tick except the ~quarterly
# renewal day.
#
# The controller is the mbentley/omada-controller Podman quadlet
# (omada.service). Its entrypoint rebuilds eap.keystore from
# /cert/tls.{crt,key} on EVERY container start; the lovenet quadlet
# drop-in omada.container.d/10-cert.conf bind-mounts CERT_DIR there
# read-only. So a renewal = install the pair + restart omada.service.
#
# INSTALL: this file is NOT Flux-managed. Rob installs it on brain once
# (see README.md). It is checked into the repo for review + history only.
#
# Prime directive: never restart Omada with a missing/invalid cert.
#   - fetch/parse failure  => leave the cert untouched; exit 0, or exit 1
#     once the INSTALLED cert is within ALERT_DAYS of expiry (so a dead
#     sync fails the unit long before browsers notice)
#   - restart that does not serve the new cert => roll back to the
#     previous cert, verify the rollback, write a failure marker so the
#     next nightly run does not retry (and restart) again; exit 1
#     (exit 2 if the rollback did not come back either)
#
# Exit codes: 0 ok/no-op, 1 needs attention, 2 controller may be down.

set -euo pipefail

# --- config -----------------------------------------------------------
API="${OMADA_SYNC_API:-https://192.168.6.1:6443}"   # kube-vip controlplane VIP
NS="network"
SECRET="thesteamedcrab-com-tls"           # LE wildcard *.thesteamedcrab.com
CONF_DIR="${OMADA_SYNC_CONF_DIR:-/etc/omada-cert-sync}"
TOKEN_FILE="${CONF_DIR}/token"            # SA token (Rob populates)
CA_FILE="${CONF_DIR}/ca.crt"              # cluster CA (Rob populates)

# Names the cert must cover: the admin UI and the guest portal.
HOSTS=(omada.thesteamedcrab.com guest-portal.thesteamedcrab.com)
MIN_DAYS=7                                # refuse to install a cert closer to expiry
ALERT_DAYS=14                             # fail the unit if the installed cert is this close

SERVICE="${OMADA_SYNC_SERVICE:-omada.service}"
CERT_DIR="${OMADA_SYNC_CERT_DIR:-/opt/omada/cert}"   # mounted at /cert (10-cert.conf)
KEYSTORE="${OMADA_SYNC_KEYSTORE:-/opt/omada/data/keystore/eap.keystore}"
# Where to confirm the served cert: manage UI on loopback, HTTPS portal on
# the guest gateway. Both work with Network=host and with per-IP PublishPort.
read -r -a TARGETS <<<"${OMADA_SYNC_TARGETS:-127.0.0.1:8043 10.10.30.1:8843}"
# The HTTP guest portal (no TLS) — checked after a restart because past
# restarts have reset Access Config; a TCP connect works in both net modes.
PORTAL_HTTP="${OMADA_SYNC_PORTAL_HTTP:-10.10.30.1:8089}"
WAIT_SECS="${OMADA_SYNC_WAIT_SECS:-300}"   # start is 60-120s; stop force-kills at 30s
PREV_BASE="${OMADA_SYNC_PREV_BASE:-/var/lib/omada-cert-sync}"   # snapshots + failure markers (0700; StateDirectory=)
PREV_KEEP=3
OWNER="${OMADA_SYNC_OWNER:-root}"         # owner of the installed pair
LOCK="${OMADA_SYNC_LOCK:-/run/omada-cert-sync.lock}"

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
umask 077

log() { logger -t omada-cert-sync -- "$*"; echo "omada-cert-sync: $*"; }

# Non-fatal exit that leaves the cert as-is — unless the installed cert is
# about to expire, in which case "nothing done" is itself the failure.
bail_clean() {
  log "$*"
  if [[ -r "$CERT_DIR/tls.crt" ]] \
     && ! openssl x509 -in "$CERT_DIR/tls.crt" -noout -checkend $((ALERT_DAYS * 86400)) >/dev/null 2>&1; then
    log "ERROR: installed cert expires within ${ALERT_DAYS} days and this run could not renew it"
    exit 1
  fi
  exit 0
}

# One run at a time (timer vs a manual run).
exec 9>"$LOCK"
flock -n 9 || { log "another run holds $LOCK; skipping"; exit 0; }

# --- preconditions ----------------------------------------------------
[[ -r "$TOKEN_FILE" ]] || bail_clean "token file $TOKEN_FILE missing/unreadable"
[[ -r "$CA_FILE"    ]] || bail_clean "CA file $CA_FILE missing/unreadable"
# With the drop-in installed, a missing bind source stops omada from starting.
[[ -d "$CERT_DIR"   ]] || { log "ERROR: $CERT_DIR missing (install -d -m 0700 $CERT_DIR)"; exit 1; }
# The generated unit must carry the /cert mount, or the pair is never read.
# Capture first: `systemctl cat | grep -q` SIGPIPEs under pipefail.
unit="$(systemctl cat "$SERVICE" 2>/dev/null)" || bail_clean "cannot read $SERVICE"
grep -qF -- "${CERT_DIR}:/cert:" <<<"$unit" \
  || bail_clean "$SERVICE has no ${CERT_DIR}:/cert mount (install 10-cert.conf + daemon-reload)"

# Bearer header from a 0600 file, never on curl's command line.
printf 'Authorization: Bearer %s\n' "$(< "$TOKEN_FILE")" > "$WORK/auth"

# --- fetch ------------------------------------------------------------
# On unreachable cluster (e.g. down at renewal) curl -f fails.
if ! resp="$(curl -fsS --max-time 15 --cacert "$CA_FILE" -H @"$WORK/auth" \
      "${API}/api/v1/namespaces/${NS}/secrets/${SECRET}" 2>/dev/null)"; then
  bail_clean "cluster API unreachable or secret fetch failed; cert untouched"
fi

jq -r '.data["tls.crt"] // empty' <<<"$resp" | base64 -d > "$WORK/tls.crt" 2>/dev/null || true
jq -r '.data["tls.key"] // empty' <<<"$resp" | base64 -d > "$WORK/tls.key" 2>/dev/null || true
unset resp

# --- validate ---------------------------------------------------------
[[ -s "$WORK/tls.crt" && -s "$WORK/tls.key" ]] || bail_clean "secret missing tls.crt/tls.key; cert untouched"
openssl x509 -in "$WORK/tls.crt" -noout 2>/dev/null || bail_clean "fetched tls.crt not a valid cert; cert untouched"
openssl pkey -in "$WORK/tls.key" -noout 2>/dev/null || bail_clean "fetched tls.key not a valid key; cert untouched"

crt_pub="$(openssl x509 -in "$WORK/tls.crt" -noout -pubkey | openssl sha256)"
key_pub="$(openssl pkey -in "$WORK/tls.key" -pubout | openssl sha256)"
[[ "$crt_pub" == "$key_pub" ]] || bail_clean "fetched cert and key do not match; cert untouched"
for h in "${HOSTS[@]}"; do
  chk="$(openssl x509 -in "$WORK/tls.crt" -noout -checkhost "$h" 2>/dev/null || true)"
  [[ "$chk" == *"does match"* ]] || bail_clean "fetched cert does not cover $h; cert untouched"
done
openssl x509 -in "$WORK/tls.crt" -noout -checkend $((MIN_DAYS * 86400)) >/dev/null \
  || bail_clean "fetched cert has < ${MIN_DAYS} days left; cert untouched"

# --- diff -------------------------------------------------------------
fp() { { openssl x509 -noout -fingerprint -sha256 2>/dev/null || true; } | sed 's/.*=//'; }
serving_fp() { # <host:port> — fingerprint served there now (empty if unreachable)
  timeout 10 openssl s_client -connect "$1" -servername "${HOSTS[0]}" </dev/null 2>/dev/null | fp || true
}

new_fp="$(fp < "$WORK/tls.crt")"
cur_fp=""
if [[ -r "$CERT_DIR/tls.crt" ]]; then cur_fp="$(fp < "$CERT_DIR/tls.crt")"; fi
srv_fp="$(serving_fp "${TARGETS[0]}")"

install -d -m 0700 "$PREV_BASE"   # manual runs: the unit's StateDirectory= is absent
marker="$PREV_BASE/failed.${new_fp//:/}"
if [[ -e "$marker" ]]; then
  log "ERROR: installing ${new_fp} failed before (see $marker); not retrying. Fix the cause, then rm the marker."
  exit 1
fi

reload_only=0
if [[ "$new_fp" == "$cur_fp" ]]; then
  # Installed already. Only act if the controller is up but serving
  # something else (a previous restart never took). If it is down or
  # starting, leave it to Restart=always / the connector healthcheck.
  [[ -z "$srv_fp" || "$srv_fp" == "$new_fp" ]] && bail_clean "cert unchanged (${new_fp}); no action"
  log "cert installed but ${TARGETS[0]} serves ${srv_fp}; restarting to load it"
  reload_only=1
elif [[ -z "$cur_fp" && -z "$srv_fp" ]]; then
  # First install onto a controller we haven't seen healthy: no baseline
  # to verify a rollback against. Wait for a run where it is serving.
  bail_clean "first install deferred: ${TARGETS[0]} not serving (controller down or wedged)"
else
  log "cert changed (old=${cur_fp:-none} new=${new_fp}); installing"
fi

# --- snapshot previous -------------------------------------------------
prev="$(mktemp -d "${PREV_BASE}/omada-cert-prev.XXXXXX")"
for f in tls.crt tls.key; do
  if [[ -f "$CERT_DIR/$f" ]]; then cp -p "$CERT_DIR/$f" "$prev/$f"; fi
done
# First install: no previous pair, so keep the keystore the image will
# overwrite (TP-Link self-signed) — rollback restores it.
if [[ ! -f "$prev/tls.crt" && -f "$KEYSTORE" ]]; then cp -p "$KEYSTORE" "$prev/eap.keystore"; fi
log "previous state saved in ${prev}"
# Prune old snapshots (they hold private keys); keep the newest PREV_KEEP.
find "$PREV_BASE" -maxdepth 1 -type d -name 'omada-cert-prev.*' -printf '%T@ %p\n' \
  | sort -rn | tail -n +$((PREV_KEEP + 1)) | cut -d' ' -f2- \
  | while read -r d; do rm -rf -- "$d"; done

install_pair() { # <crt> <key> — each file replaced by rename (no partial file is ever visible)
  install -m 0600 -o "$OWNER" -g "$OWNER" "$1" "$CERT_DIR/tls.crt.new"
  install -m 0600 -o "$OWNER" -g "$OWNER" "$2" "$CERT_DIR/tls.key.new"
  mv -f "$CERT_DIR/tls.key.new" "$CERT_DIR/tls.key"
  mv -f "$CERT_DIR/tls.crt.new" "$CERT_DIR/tls.crt"
}

wait_for_fp() { # <fingerprint> — every target serves it before the deadline
  local want="$1" t ok deadline=$((SECONDS + WAIT_SECS))
  while (( SECONDS < deadline )); do
    ok=1
    for t in "${TARGETS[@]}"; do [[ "$(serving_fp "$t")" == "$want" ]] || ok=0; done
    (( ok )) && return 0
    sleep 5
  done
  return 1
}

restart_omada() { # never aborts the script: a failed restart still gets verified/rolled back
  # 9>&- : children must not inherit the run lock
  systemctl reset-failed "$SERVICE" 9>&- 2>/dev/null || true   # clear a start-limit hit
  systemctl restart "$SERVICE" 9>&- || log "systemctl restart $SERVICE rc=$?; verifying anyway"
}

portal_http_up() { # TCP connect only, retried ~30s; catches a lost/moved portal port, not a wrong Portal URL
  local i
  for i in 1 2 3 4 5 6; do
    timeout 5 bash -c "exec 3<>/dev/tcp/${PORTAL_HTTP%:*}/${PORTAL_HTTP##*:}" 2>/dev/null && return 0
    (( i < 6 )) && sleep 5
  done
  return 1
}

# --- install + restart -------------------------------------------------
install_pair "$WORK/tls.crt" "$WORK/tls.key"
log "restarting ${SERVICE} (controller UI/API down ~1-3 min; forwarding unaffected)"
restart_omada

if wait_for_fp "$new_fp"; then
  log "OK: ${TARGETS[*]} serve ${new_fp}"
  if ! portal_http_up; then
    log "WARNING: guest portal ${PORTAL_HTTP} not accepting connections after restart (Access Config reset?); cert is fine"
    exit 1
  fi
  exit 0
fi

# --- roll back ---------------------------------------------------------
: > "$marker"
if (( reload_only )); then
  # Nothing to roll back to: the pair on disk was already this cert. The
  # controller is likely up serving something else (e.g. a UI-uploaded cert).
  log "ERROR: ${TARGETS[*]} still not serving installed cert ${new_fp} after restart; not rolling back (marker ${marker})"
  exit 1
fi
log "FAIL: ${TARGETS[*]} not serving ${new_fp} after ${WAIT_SECS}s; rolling back"
if [[ -f "$prev/tls.crt" && -f "$prev/tls.key" ]]; then
  install_pair "$prev/tls.crt" "$prev/tls.key"
  want="$(fp < "$prev/tls.crt")"
else
  # First install: empty CERT_DIR so the image stops importing, and put
  # the pre-change keystore back (the image only touches it when /cert
  # holds a pair). Expect whatever was served before the change.
  rm -f -- "$CERT_DIR/tls.crt" "$CERT_DIR/tls.key"
  if [[ -f "$prev/eap.keystore" ]]; then cp -p "$prev/eap.keystore" "$KEYSTORE"; fi
  # The image never rewrites eap.cer, so it still holds the TP-Link cert.
  want="${srv_fp:-$(fp < "${KEYSTORE%/*}/eap.cer" 2>/dev/null || true)}"
fi
restart_omada

if [[ -n "$want" ]] && wait_for_fp "$want"; then
  log "ERROR: rolled back to previous cert (${want}); new cert NOT installed. Investigate: journalctl -u ${SERVICE} -n 100 (snapshot in ${prev}; marker ${marker})"
  exit 1
fi
log "CRITICAL: rollback did not come back serving ${want:-the previous cert}; ${SERVICE} may be down. Check: systemctl status ${SERVICE}; journalctl -u ${SERVICE} -n 100 (snapshot in ${prev})"
exit 2
