#!/usr/bin/env bash
# wake-node.sh -- power on a switched-off node with a Wake-on-LAN magic packet
# sent from another node on the same L2 segment.
#
# The target's MAC comes from Prometheus (node_network_info over the last
# 30 days), so the target does not have to be up. The packet is sent by
# busybox `ether-wake` from a short-lived `kubectl debug node/<peer>` pod,
# which runs in the peer's host network namespace (the same mechanism as
# `just k8s node-shell`).
#
# The target needs Wake on LAN enabled in its BIOS and its NIC armed for
# magic packets (`ethtool <if>` shows `Wake-on: g`). The M910x BIOS baseline
# sets both.
#
# Usage: tools/wake-node.sh [--dry-run|--force] <node>
#        (or: just k8s wake-node [--dry-run|--force] <node>)
#   <node>     node name, short (worker1) or full
#   --dry-run  resolve the MAC and peer, send nothing
#   --force    send even if the node is Ready (harmless; used for testing)
#
# Exit codes: 0 = packet sent (or dry run); 1 = node already Ready;
#             2 = precondition failed (unknown node, no/ambiguous MAC, no
#                 peer, peer not on the target's L2 segment, send failed).
set -euo pipefail

PROM_PATH=/api/v1/namespaces/observability/services/kube-prometheus-stack-prometheus:9090/proxy/api/v1/query
IMAGE=mirror.gcr.io/alpine:latest

usage() { sed -n '2,/^set -euo/p' "$0" | sed -E 's/^# ?//;/^set -euo/d' >&2; exit 2; }
die() { echo "ERROR: $*" >&2; exit 2; }

MODE=send
case "${1:-}" in
  --dry-run) MODE=dry-run; shift ;;
  --force) MODE=force; shift ;;
  -h|--help|"") usage ;;
esac
[ $# -eq 1 ] || usage
ARG=$1

command -v kubectl >/dev/null || die "kubectl not found"
command -v jq >/dev/null || die "jq not found"

NODE=$(kubectl get nodes -o name | sed 's|^node/||' | grep -E "^${ARG}(\.|$)" || true)
[ "$(printf '%s\n' "$NODE" | grep -c .)" = 1 ] || die "node '$ARG' matches $(printf '%s\n' "$NODE" | grep -c .) nodes"

READY=$(kubectl get node "$NODE" -o jsonpath='{.status.conditions[?(@.type=="Ready")].status}')
TARGET_IP=$(kubectl get node "$NODE" -o jsonpath='{.status.addresses[?(@.type=="InternalIP")].address}')
[ -n "$TARGET_IP" ] || die "no InternalIP for $NODE"
if [ "$READY" = True ] && [ "$MODE" = send ]; then
  echo "$NODE is already Ready; nothing to wake (use --force to send anyway)."
  exit 1
fi

# VLAN sub-interfaces share the parent's MAC, so exactly one address must remain.
Q="max by (address) (last_over_time(node_network_info{instance=~\"${NODE}:.*\",device=~\"(en|eth).*\",address=~\"([0-9a-f]{2}:){5}[0-9a-f]{2}\"}[30d]))"
MACS=$(kubectl get --raw "${PROM_PATH}?query=$(jq -rn --arg q "$Q" '$q|@uri')" | jq -r '.data.result[].metric.address' | sort -u)
[ -n "$MACS" ] || die "Prometheus has no NIC MAC for $NODE in the last 30 days"
[ "$(printf '%s\n' "$MACS" | grep -c .)" = 1 ] || die "ambiguous MACs for $NODE: $(printf "%s " "$MACS" | tr "\n" " ")"
MAC=$MACS

# Peer: a Ready node other than the target. Untainted workers first, so the
# debug pod avoids dedicated nodes (GPU, Coral) and the control plane.
PEER=$(kubectl get nodes -o json | jq -r --arg t "$NODE" '
  [.items[]
   | select(.metadata.name != $t)
   | select(any(.status.conditions[]; .type == "Ready" and .status == "True"))
   | {n: .metadata.name,
      rank: ((if (.spec.taints // []) == [] then 0 else 2 end)
           + (if .metadata.labels | has("node-role.kubernetes.io/control-plane") then 1 else 0 end))}]
  | sort_by(.rank, .n) | .[0].n // empty')
[ -n "$PEER" ] || die "no Ready peer node to send from"

echo "target: $NODE ($TARGET_IP, Ready=$READY)  mac: $MAC  peer: $PEER"
[ "$MODE" = dry-run ] && { echo "dry run: nothing sent"; exit 0; }

ERR=$(mktemp); trap 'rm -f "$ERR"' EXIT
OUT=$(kubectl debug "node/$PEER" -n kube-system --profile=sysadmin --image="$IMAGE" -i -- sh -c "
  r=\$(ip -o route get $TARGET_IP) || exit 4
  case \"\$r\" in *' via '*) echo \"NOT-SAME-L2: \$r\"; exit 3 ;; esac
  dev=\$(echo \"\$r\" | sed -n 's/.* dev \([^ ]*\).*/\1/p')
  ether-wake -b -i \"\$dev\" $MAC && echo \"SENT via \$dev\"" 2>"$ERR") || true
# kubectl debug announces the pod on stdout; check stderr too in case that moves.
POD=$(printf '%s\n' "$OUT" | cat - "$ERR" | sed -n 's/.*Creating debugging pod \([^ ]*\) with .*/\1/p' | head -1)
if [ -n "$POD" ]; then
  kubectl -n kube-system delete pod "$POD" --wait=false >/dev/null 2>&1 || echo "WARN: could not delete debug pod $POD" >&2
else
  echo "WARN: debug pod name not found; check: kubectl -n kube-system get pods | grep node-debugger-${PEER%%.*}" >&2
fi

case "$OUT" in
  *"SENT via "*) echo "magic packet ${OUT##*SENT via }-> $MAC; $NODE should boot within ~1 min (watch: kubectl get node $NODE -w)" ;;
  *NOT-SAME-L2*) die "peer $PEER is not on $NODE's L2 segment: ${OUT#*NOT-SAME-L2: }" ;;
  *) die "send failed on $PEER: $(printf '%s\n' "$OUT" | grep -v 'Creating debugging pod' | tr '\n' ' ')$(tr '\n' ' ' < "$ERR")" ;;
esac
