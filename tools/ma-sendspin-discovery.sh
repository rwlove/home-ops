#!/usr/bin/env bash
# Pin the Home Assistant Voice PE satellites in Music Assistant's Sendspin
# provider (`manual_discovery_ip_addresses`). Without it the satellites'
# Music Assistant mirror players wedge `unavailable` until the satellite is
# rebooted (home-ops#14839). The value lives in MA's own settings on its data
# volume, so a rebuild without a volume restore loses it; this script puts it
# back.
#
# Usage:
#   tools/ma-sendspin-discovery.sh [--dry-run] [host...]
#
# Hosts default to the satellites' DHCP-reserved names (fixed addresses in
# lovenet-network-configuration dhcpd.conf) and are resolved at run time, so
# no address is stored here. Talks to MA's built-in MCP server through a
# port-forward. Idempotent: does nothing when the setting already matches.
# A real write reloads the Sendspin provider (the satellites reconnect within
# seconds); --dry-run shows the diff without writing.
set -euo pipefail

dry_run=false
if [[ ${1:-} == --dry-run ]]; then dry_run=true; shift; fi
hosts=("$@")
((${#hosts[@]})) || hosts=(hass-voice-familyroom hass-voice-bedroom hass-voice-gym)

fail() { echo "ma-sendspin-discovery: $*" >&2; exit 1; }
for bin in kubectl curl jq getent; do command -v "$bin" >/dev/null || fail "$bin not found"; done

ips=()
for h in "${hosts[@]}"; do
  ip=$(getent ahostsv4 "$h" | awk 'NR == 1 {print $1}' || true)
  [[ -n "$ip" ]] || fail "cannot resolve $h"
  ips+=("$ip")
done
want=$(printf '%s\n' "${ips[@]}" | jq -R . | jq -cs 'sort')

port=${MA_PORT_FORWARD:-18095}
kubectl -n media port-forward svc/music-assistant "$port:8095" >/dev/null 2>&1 &
pf=$!
trap 'kill "$pf" 2>/dev/null || true' EXIT
for _ in $(seq 30); do curl -s -o /dev/null "http://127.0.0.1:$port/" && break; sleep 0.5; done

url="http://127.0.0.1:$port/mcp"
hdr=(-H 'content-type: application/json' -H 'accept: application/json, text/event-stream'
  -H 'mcp-protocol-version: 2025-11-25')
sid=$(curl -sf -D - -o /dev/null -X POST "$url" "${hdr[@]}" \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25","capabilities":{},"clientInfo":{"name":"ma-sendspin-discovery","version":"1"}}}' |
  awk 'tolower($1) == "mcp-session-id:" {print $2}' | tr -d '\r')
[[ -n "$sid" ]] || fail "Music Assistant MCP handshake failed"
curl -sf -o /dev/null -X POST "$url" "${hdr[@]}" -H "mcp-session-id: $sid" \
  -d '{"jsonrpc":"2.0","method":"notifications/initialized"}'

# call <tool> <arguments-json>: print the tool's structured result.
call() {
  local out
  out=$(curl -sf -X POST "$url" "${hdr[@]}" -H "mcp-session-id: $sid" \
    -d "$(jq -cn --arg n "$1" --argjson a "$2" \
      '{jsonrpc: "2.0", id: 2, method: "tools/call", params: {name: $n, arguments: $a}}')" |
    sed -n 's/^data: //p')
  if [[ $(jq -r 'has("error") or (.result.isError // false)' <<<"$out") == true ]]; then
    fail "$1 failed: $out"
  fi
  jq -c '.result.structuredContent // (.result.content[0].text | fromjson)' <<<"$out"
}

have=$(call config_get_provider '{"instance_id":"sendspin"}' |
  jq -c '[.values[] | select(.key == "manual_discovery_ip_addresses") | .value[]?] | sort')
echo "want: $want"
echo "have: $have"
if [[ "$have" == "$want" ]]; then
  echo "Sendspin manual discovery already matches; nothing to do."
  exit 0
fi
echo "Applying (dry_run=$dry_run)."
call config_set_provider_value \
  "$(jq -cn --argjson v "$want" --argjson d "$dry_run" \
    '{instance_id: "sendspin", key: "manual_discovery_ip_addresses", value: $v, dry_run: $d}')" | jq .
