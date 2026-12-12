#!/usr/bin/env bash
# mcp-stateless-sweep.sh -- flag MCP federation backends that keep sessions.
#
# The mcp-gateway broker opens one backend session per client session and
# never DELETEs it, so a stateful backend with no idle-session reaping grows
# until it is OOM-killed (netbox-mcp, 2026-12-04). See
# .agents/instructions/mcp-backend-network-policy.md.
#
# For every MCPServerRegistration: follow it to its HTTPRoute backend Service,
# port-forward that Service, send ONE initialize, and check the response for
# an Mcp-Session-Id header. The session is DELETEd right after, so the sweep
# leaves nothing behind. Read-only otherwise.
#
# Exit codes: 0 = every backend is stateless or on the allowlist;
#             1 = a backend is stateful and NOT on the allowlist;
#             2 = a backend could not be probed (no all-clear is printed).
#
# Usage: tools/mcp-stateless-sweep.sh   (or: just k8s mcp-stateless-sweep)
set -euo pipefail

# Known stateful backends, each checked and accepted 2026-12-05: either the
# server reaps idle sessions itself, or it holds real per-session state.
# Flat 14-day memory on all of them. Adding a name here needs the same check.
ALLOWLIST=(
  chrome-tools            # live browser session per client
  cilium-hubble-tools
  comfyui-tools
  cooter-tools
  ghidra-tools            # interactive RE session
  gordon-tools
  grocy-tools
  homebox-tools
  litellm-tools           # same mcp-openapi-proxy image as tim/vikunja; 14-day flat-memory check pending (added 2026-12-12)
  lloyd-tools
  music-assistant-tools   # upstream server
  omada-tools             # upstream leak, accepted
  tim-tools
  vikunja-tools
)

allowed() {
  local n
  for n in "${ALLOWLIST[@]}"; do [[ $n == "$1" ]] && return 0; done
  return 1
}

INIT='{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"mcp-stateless-sweep","version":"1"}}}'

# registration route-namespace service port path, one per line
mapfile -t rows < <(
  kubectl get mcpserverregistrations.mcp.kuadrant.io -n mcp-system -o json \
    | python3 -c '
import json, subprocess, sys
for reg in json.load(sys.stdin)["items"]:
    route = reg["spec"]["targetRef"]["name"]
    r = json.loads(subprocess.check_output(
        ["kubectl", "-n", "mcp-system", "get", "httproute", route, "-o", "json"]))
    ref = r["spec"]["rules"][0]["backendRefs"][0]
    print(reg["metadata"]["name"], ref.get("namespace", "mcp-system"), ref["name"],
          ref.get("port", 80), reg["spec"].get("path", "/mcp"))
'
)

port=19400
unexpected=() errors=() stale=()
for row in "${rows[@]}"; do
  read -r reg ns svc sport path <<<"$row"
  port=$((port + 1))
  kubectl -n "$ns" port-forward "svc/$svc" "$port:$sport" >/dev/null 2>&1 &
  pf=$!
  for _ in $(seq 1 30); do
    (exec 3<>"/dev/tcp/127.0.0.1/$port") 2>/dev/null && break
    sleep 0.3
  done
  hdr=$(curl -s -m 15 -o /dev/null -D - -X POST "http://127.0.0.1:$port$path" \
    -H 'content-type: application/json' -H 'accept: application/json, text/event-stream' \
    -d "$INIT" 2>/dev/null || true)
  status=$(awk 'NR==1{print $2}' <<<"$hdr")
  sid=$(awk 'tolower($1)=="mcp-session-id:"{print $2}' <<<"$hdr" | tr -d '\r')
  if [[ -n $sid ]]; then
    curl -s -m 5 -o /dev/null -X DELETE "http://127.0.0.1:$port$path" -H "mcp-session-id: $sid" || true
  fi
  kill "$pf" 2>/dev/null || true
  wait "$pf" 2>/dev/null || true

  if [[ ! $status =~ ^2 ]]; then
    verdict="ERROR (HTTP ${status:-none})"
    errors+=("$reg")
  elif [[ -n $sid ]] && allowed "$reg"; then
    verdict="stateful (allowlisted)"
  elif [[ -n $sid ]]; then
    verdict="STATEFUL -- not allowlisted"
    unexpected+=("$reg")
  elif allowed "$reg"; then
    verdict="stateless (allowlisted -- remove it from ALLOWLIST)"
    stale+=("$reg")
  else
    verdict="stateless"
  fi
  printf '%-24s %-12s %-22s %s\n' "$reg" "$ns" "$svc" "$verdict"
done

echo
if ((${#stale[@]})); then
  echo "Allowlist is stale; now stateless: ${stale[*]}"
fi
if ((${#errors[@]})); then
  echo "Could not probe: ${errors[*]} -- result incomplete, fix and re-run."
  exit 2
fi
if ((${#unexpected[@]})); then
  echo "Stateful and not allowlisted: ${unexpected[*]}"
  echo "Make it stateless (fastmcp: FASTMCP_STATELESS_HTTP=true; official mcp SDK:"
  echo "FastMCP(..., stateless_http=True); stdio behind mcp-proxy: --stateless)."
  exit 1
fi
echo "OK: ${#rows[@]} backends, none unexpectedly stateful."
