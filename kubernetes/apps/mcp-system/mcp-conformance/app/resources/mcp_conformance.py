#!/usr/bin/env python3
"""mcp_conformance.py -- Phase 1 MCP federation conformance harness (mcp-platform).

Probes the Kuadrant mcp-gateway broker through the SAME public ingress path,
auth mechanism, and per-consumer X-Mcp-Virtualserver scoping that each real
consumer (kagent, laptop Claude, Open WebUI) actually uses -- never a
cluster-internal shortcut (docs/src/mcp_gateway_access_design.md Decision
1b). The whole point: "tools/list said healthy, tools/call was dead" was the
signature behind two real 2026-11-17 incidents, both invisible to CR status
and only found by rolling to prod and watching a real call fail. This job
automates that watch.

Four check types:

  Check A -- catalog scan (one tools/list per consumer profile). The prefix-presence sub-check (did a whole backend silently
    vanish from the served catalog -- the single-version
    supportedProtocolVersions regression class, home-ops#15975/#16001) reads
    the MCPServerRegistrations and MCPVirtualServers from the k8s API and
    flags a registration that a probed virtual server declares tools for but
    that serves none of them in ANY probed catalog. Each profile dials its
    consumer's own route, so a profile's `virtualserver` is the set that route
    must serve and `vs_header` only mirrors what the real client sends. There
    is no unscoped session: no route serves the full aggregate. The fail-open sub-check flags a scoped profile
    that lists more tools than its virtual server declares. (A former
    schema-dialect sub-check -- flag any pre-2020-12 `$schema` because
    Claude Code dropped such tools, anthropics/claude-code#88882 -- was
    removed 2026-11-21: Claude Code 2.1.296 registers and calls draft-07
    tools, and the broker no longer strips the label.)

  Edge gates -- the broker FAILS OPEN on a virtual server it does not know.
    Each consumer dials its own route (/kagent/mcp, /laptop/mcp,
    /openwebui/mcp), which SETS X-Mcp-Virtualserver server-side; its gate sends
    a spoofed header and two header lines and requires exactly that route's own
    tool count, a wrong path and requires 404, and no or an invalid token and
    requires 401. The general route (mcp-gateway-internal) accepts /mcp only
    when the header exactly equals a live virtual server; its gate sends no
    header, unknown, comma-joined and two-line cases and requires 404 or the
    first valid value's count. That gate goes with the route (stage 2 step 7).
    A foreign client's 403 is not probed: this probe's own client is admitted
    on every route, and it never reads another consumer's credential.

  Check B -- a real tools/call, one canary tool per backend (from
    canary-tools.yaml), against every consumer profile whose OWN live
    tools/list (from this same run's Check A) actually contains that tool.
    Every canary is read-only/idempotent by manifest convention -- see that
    file's header. This is the core check: it catches exactly the class of
    bug that hid behind green discovery twice in one day (the Router202511
    session hairpin and the inline-JSON-vs-SSE response stall).

  Check C -- kagent controller discovery staleness: the kagent-controller's
    cached RemoteMCPServer(ai/mcp-gateway).status.discoveredTools count vs
    the live MCPVirtualServer(mcp-system/kagent) declared tool count. A
    mismatch means the broker and virtualserver are fine but the
    controller's one-shot discovery cache is stale -- proven twice
    (2026-11-14, 2026-11-16) -- a class no protocol-level broker probe can
    ever catch, since the bug isn't in the broker. A shortfall made up of
    the tools of backends Check A already found missing is NOT staleness:
    kagent re-discovered while they were gone and re-syncs on its own once
    they return (2026-12-04: 324/328 for the 4 netbox_* tools, back to 328
    within 15 min). That case is logged, not reported a second time.

  Check D -- strict 2025 client: Checks A-C speak protocol 2026-07-28 and
    only ask "did the call succeed". A strict 2025-family client (the
    TypeScript and Python MCP SDKs) also rejects any tools/call result that
    lacks the structuredContent its tool's outputSchema promises. That is
    the break fork patch 0002 fixed, upstream as Kuadrant/mcp-gateway#1695
    in v1.2.0: github-mcp v2 advertises no outputSchema on a 2025 session
    and returns no structuredContent, but the broker served 2025 clients
    the schema from its 2026 listing (home-ops#15717). Check D opens one
    2025-06-18 session on the laptop profile, and for each canary tool that
    advertises an outputSchema there, requires structuredContent that is
    an object holding the schema's required top-level fields. It also
    fails when the broker answers a 2025-06-18 initialize with another
    version, which a 2025-only client refuses. A mismatch is confirmed once
    on a fresh session before it counts; a call that errors is left to
    Check B.

Backend pod health: every per-backend finding (Check A vanished, Check B
failing) reads the backend's own pods -- MCPServerRegistration -> HTTPRoute
-> Service selector -> pods, plus metrics.k8s.io -- and, when they are
unhealthy (not Ready, waiting, terminated/OOMKilled in the last 2h, or at
>=85% of the memory limit), states that as the likely cause instead of a
generic guess. On 2026-12-04 three emails blamed NetBox, the registration
and the kagent cache in turn; the cause of all three was the netbox-mcp pod
at its memory limit, then OOMKilled. Best-effort: a lookup error leaves the
generic text in place.

Auth: mints its OWN short-lived bearer each run from its own Authelia
client, `mcp-conformance` (client_id/secret from the
mcp-conformance-authelia-client secret, scope mcp-gateway), the same
client-credentials flow the consumers' rotators use -- authenticates as
itself (sub=mcp-conformance), never borrows a live consumer's token.

Confirm-before-report: a failed Check B canary is retried ONCE in-run, after
CONFIRM_DELAY_S on a FRESH session, and only becomes a finding if the retry
also fails (per feedback_alert_only_on_sustained_not_transient). A single
pooled-connection reset (503 "connection termination" in ~0.1s), a one-off
upstream 504, or a momentary timeout self-heals and stays silent; a real
outage fails both attempts and still reports on the same run. Safe because
every canary is read-only by manifest rule.

Cluster-settle gate: before ANY email, the probe lists the nodes. If a node
is NotReady now, or its Ready condition changed in the last NODE_SETTLE_S,
the run logs its findings and exits WITHOUT emailing -- the failures are a
symptom of the node event (cutover, reboot, partition), not of federation,
and the node event has its own alerts. 2026-12-06: a switch-core trunk LAG
cutover took five nodes NotReady 09:14-09:18 ET; Authelia's Postgres primary
failed over and the probe sent three emails (two "token mint" failures, one
two-backend failure), none actionable. Once nodes have been stable for
NODE_SETTLE_S, a failure that is still there reports on the next run.

Token mint retries: a 5xx/timeout from Authelia is retried
MINT_RETRY_DELAYS_S before it counts (a CNPG failover under Authelia returns
500/503 for seconds to minutes). A 4xx is never retried -- that is our
client credential being rejected, which no amount of waiting fixes, and it
emails straight away with that diagnosis.

Reporting: SILENT (exit 0, no email) on a full pass. Any finding sends ONE
notify-mcp email, one plain-English block per broken backend (what's broken,
who's affected, likely cause, where to look, raw error last), per
feedback_agent_notifications_must_be_actionable. A
probe-infrastructure failure (can't mint a token, can't reach the broker at
all) is reported as its own distinct category so "the harness broke" never
reads as "the fleet is down."

Stdlib only -- mirrors local-cron's a2a_client.py/crusher_review.py
conventions (same no-deps, same notify-mcp /send contract). canary-tools.yaml
is valid JSON (kept as *.yaml for human skimmability) so it parses with the
stdlib json module -- no PyYAML dependency.
"""
import calendar
import http.client
import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

BROKER_HOST = os.environ["BROKER_HOST"]
AUTH_TOKEN_URL = os.environ["AUTH_TOKEN_URL"]
NOTIFY_URL = os.environ.get("NOTIFY_URL", "http://notify-mcp.mcp-system:8060/send")
CANARY_FILE = os.environ.get("CANARY_FILE", "/app/canary-tools.yaml")
AGENT_NAME = "mcp-platform"
HTTP_TIMEOUT = 15
INIT_TIMEOUT = 20
PROTOCOL_VERSION = "2026-07-28"  # what Checks A-C negotiate
STRICT_PROFILE = "laptop"  # Check D's profile: the broadest /mcp/stateful view
STRICT_PROTOCOL_VERSION = "2025-06-18"  # Check D: a strict 2025-family SDK client
CONFIRM_DELAY_S = 5  # wait before the one in-run confirm retry of a failed canary
# Cap on confirm retries per run: each costs up to ~CONFIRM_DELAY_S + INIT_TIMEOUT
# + HTTP_TIMEOUT, and a multi-backend outage must still report inside the
# Job's activeDeadlineSeconds (360; a clean run is ~2m). Past the cap, failures report unconfirmed.
MAX_CONFIRM_RETRIES = 4
_confirm_budget = [MAX_CONFIRM_RETRIES]
# Hold emails while any node is NotReady or changed Ready state this recently;
# two cron intervals, so one clean run after the event has passed is enough.
NODE_SETTLE_S = 20 * 60
# Waits between token-mint attempts on a 5xx/timeout (3 attempts, ~45s total).
MINT_RETRY_DELAYS_S = (15, 30)


def log(msg):
    print(msg, flush=True)


# --------------------------------------------------------------------------
# Plain-English rendering. Robert reads these emails cold, on a phone: every
# finding says WHAT is broken, WHO loses it, the LIKELY CAUSE, and WHERE TO
# LOOK -- the raw protocol error goes last, as reference only.
# --------------------------------------------------------------------------
CONSUMER_LABELS = {
    "kagent": "the kagent agents",
    "laptop": "Claude Code on the laptop",
    "open-webui": "Open WebUI chats",
}


def consumer_label(profile_name):
    return CONSUMER_LABELS.get(profile_name, profile_name)


def sent_header(profile):
    """The X-Mcp-Virtualserver value this consumer's real client sends, or None.
    Each consumer now dials its own route, which SETS the header server-side, so
    a profile's `virtualserver` is the set that route must serve and
    `vs_header` only mirrors what the real client happens to send (the laptop's
    headersHelper still sends one; kagent and Open WebUI send none)."""
    return profile.get("vs_header")


def join_and(items):
    return items[0] if len(items) == 1 else "%s and %s" % (", ".join(items[:-1]), items[-1])


def backend_label(registration):
    return registration[:-len("-tools")] if registration.endswith("-tools") else registration


def explain_call_error(name, err):
    """(likely cause, where to look) for a failed canary call, by error class."""
    e = (err or "").lower()
    pods = "kubectl get pods -A | grep %s-mcp   (then: kubectl logs on that pod)" % name
    if "tool-reported error" in e:
        if "rate limit" in e:
            return ("the %s MCP server is up, but the service behind it is rate-limiting us." % name,
                    "usually clears on its own; only act if it repeats for hours.")
        return ("the %s MCP server is up, but the app behind it returned an error." % name,
                "check that the %s app itself is healthy and its API credentials still work; %s" % (name, pods))
    if "jsonrpc error" in e:
        return ("the gateway rejected the call -- a registration or tool-scoping problem, not the app.",
                "kubectl -n mcp-system get mcpserverregistration %s-tools -o yaml   (status/conditions)" % name)
    if "504" in e or "timed out" in e or "timeout" in e:
        return ("the %s MCP server did not answer in time -- usually the app behind it is slow or down." % name,
                pods)
    if "503" in e or "reset" in e or "connection" in e or "refused" in e:
        return ("the gateway could not reach the %s MCP server -- pod down/restarting, or a network "
                "policy blocking the gateway." % name, pods)
    return ("unclassified failure -- see the raw error below.", pods)


# --------------------------------------------------------------------------
# Auth -- mint our own bearer from the mcp-conformance client, same
# client-credentials flow as the consumers' rotators (e.g.
# kubernetes/apps/mcp-system/mcp-gateway/app/rotator-cronjob.yaml).
# --------------------------------------------------------------------------
def mint_token():
    body = urllib.parse.urlencode({
        "grant_type": "client_credentials",
        "client_id": os.environ["OIDC_CLIENT_ID"],
        "client_secret": os.environ["OIDC_CLIENT_SECRET"],
        "scope": "mcp-gateway",
        "audience": "mcp-gateway",
    }).encode()
    req = urllib.request.Request(AUTH_TOKEN_URL, data=body, headers={
        "Content-Type": "application/x-www-form-urlencoded",
    })
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode())["access_token"]


class CredentialRejected(Exception):
    """Authelia answered 4xx: the client credential itself is bad, not Authelia's health."""


def mint_token_with_retry():
    errors = []
    for attempt, delay in enumerate((0,) + MINT_RETRY_DELAYS_S):
        if delay:
            log("token mint attempt %d failed (%s); retrying in %ds" % (attempt, errors[-1], delay))
            time.sleep(delay)
        try:
            return mint_token()
        except urllib.error.HTTPError as e:
            if 400 <= e.code < 500:
                raise CredentialRejected("HTTP %d from the Authelia token endpoint" % e.code)
            errors.append("HTTP %d" % e.code)
        except Exception as e:
            errors.append(repr(e))
    raise RuntimeError("; ".join(errors))


# --------------------------------------------------------------------------
# MCP JSON-RPC over streamable-http. Response body may be plain JSON or an
# SSE stream of `data: {...}` lines (same shape a2a_client.py already
# handles for A2A) -- the broker responds both ways depending on route.
# --------------------------------------------------------------------------
def _parse_jsonrpc(raw):
    raw = (raw or "").strip()
    if raw.startswith("{"):
        try:
            return json.loads(raw)
        except Exception:
            return {}
    obj = {}
    for line in raw.splitlines():
        line = line.strip()
        if line.startswith("data:"):
            chunk = line[5:].strip()
            if chunk and chunk != "[DONE]":
                try:
                    obj = json.loads(chunk)
                except Exception:
                    pass
    return obj


def _post(url, headers, payload, timeout):
    body = json.dumps(payload).encode()
    h = dict(headers)
    h["Content-Type"] = "application/json"
    h["Accept"] = "application/json, text/event-stream"
    req = urllib.request.Request(url, data=body, headers=h, method="POST")
    t0 = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode(errors="replace")
            recv_headers = {k.lower(): v for k, v in r.headers.items()}
    except urllib.error.HTTPError as e:
        detail = e.read(300).decode(errors="replace") if hasattr(e, "read") else ""
        return None, None, time.monotonic() - t0, "http-error %s: %s" % (e.code, detail)
    except Exception as e:
        return None, None, time.monotonic() - t0, "transport-error: %r" % e
    return _parse_jsonrpc(raw), recv_headers, time.monotonic() - t0, None


def mcp_session(token, path, vs_header):
    """Open a fresh session against one consumer profile. Returns
    (session_id, tools, error) -- tools is the live tools/list result."""
    session_id, tools, err, _ = open_session(token, path, vs_header, PROTOCOL_VERSION)
    return session_id, tools, err


def open_session(token, path, vs_header, protocol_version):
    """mcp_session at a chosen protocol version. Returns (session_id, tools,
    error, negotiated) -- negotiated is the version the broker answered."""
    url = "https://%s%s" % (BROKER_HOST, path)
    headers = {"Authorization": "Bearer %s" % token}
    if vs_header:
        headers["X-Mcp-Virtualserver"] = vs_header
    init_payload = {
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {
            "protocolVersion": protocol_version,
            "capabilities": {},
            "clientInfo": {"name": "mcp-conformance-probe", "version": "1.0"},
        },
    }
    init_body, recv_headers, _, err = _post(url, headers, init_payload, INIT_TIMEOUT)
    if err:
        return None, None, "initialize failed: %s" % err, None
    negotiated = ((init_body or {}).get("result") or {}).get("protocolVersion")
    session_id = (recv_headers or {}).get("mcp-session-id")
    if not session_id:
        return None, None, "initialize returned no Mcp-Session-Id header", negotiated
    headers["Mcp-Session-Id"] = session_id
    if protocol_version != PROTOCOL_VERSION:
        headers["MCP-Protocol-Version"] = protocol_version
    list_body, _, _, err = _post(url, headers, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, INIT_TIMEOUT)
    if err:
        return session_id, None, "tools/list failed: %s" % err, negotiated
    tools = ((list_body or {}).get("result") or {}).get("tools") or []
    if not tools:
        return session_id, [], "tools/list returned zero tools", negotiated
    return session_id, tools, None, negotiated


def close_session(token, path, vs_header, session_id):
    """Best-effort DELETE of a session we opened (MCP streamable-HTTP session
    termination). Without it every run abandoned 3+ sessions per profile on the
    broker and, through it, on each backend -- comfyui-mcp keeps every session
    it ever saw and OOMs (~87 sessions per ~6h). Failure here is logged, never
    a finding: it is cleanup, not a conformance signal."""
    if not session_id:
        return
    headers = {"Authorization": "Bearer %s" % token, "Mcp-Session-Id": session_id}
    if vs_header:
        headers["X-Mcp-Virtualserver"] = vs_header
    req = urllib.request.Request("https://%s%s" % (BROKER_HOST, path), headers=headers, method="DELETE")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            r.read()
    except urllib.error.HTTPError as e:
        if e.code not in (404, 405):  # already gone / server doesn't support DELETE
            log("WARN: session DELETE returned %s" % e.code)
    except Exception as e:
        log("WARN: session DELETE failed: %r" % e)


def call_tool(token, path, vs_header, session_id, tool, args):
    ok, elapsed, err, _ = call_tool_result(token, path, vs_header, session_id, tool, args)
    return ok, elapsed, err


def call_tool_result(token, path, vs_header, session_id, tool, args, protocol_version=None):
    """call_tool, also returning the tools/call result object (None on failure)."""
    url = "https://%s%s" % (BROKER_HOST, path)
    headers = {"Authorization": "Bearer %s" % token, "Mcp-Session-Id": session_id}
    if vs_header:
        headers["X-Mcp-Virtualserver"] = vs_header
    if protocol_version and protocol_version != PROTOCOL_VERSION:
        headers["MCP-Protocol-Version"] = protocol_version
    d, _, elapsed, err = _post(
        url, headers,
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": tool, "arguments": args}},
        HTTP_TIMEOUT,
    )
    if err:
        return False, elapsed, err, None
    if not d:
        return False, elapsed, "empty/unparseable response body", None
    if "error" in d:
        return False, elapsed, "jsonrpc error: %s" % json.dumps(d["error"])[:300], None
    result = d.get("result") or {}
    if result.get("isError"):
        return False, elapsed, "tool-reported error: %s" % json.dumps(result)[:300], None
    return True, elapsed, None, result


# --------------------------------------------------------------------------
# Check A -- prefix-presence (full-aggregate profile only).
# --------------------------------------------------------------------------
def vs_tool_names(vs):
    """Declared tool names of one MCPVirtualServer object (strings or {name: ...})."""
    return [t if isinstance(t, str) else (t or {}).get("name", "")
            for t in (vs.get("spec") or {}).get("tools") or []]


def read_registry():
    """(registrations, declared, error) from the k8s API. registrations: list of
    {registration, prefix}; declared: 'namespace/name' -> declared tool names."""
    try:
        regs = k8s_get("/apis/mcp.kuadrant.io/v1/namespaces/mcp-system/mcpserverregistrations")
        vss = k8s_get("/apis/mcp.kuadrant.io/v1/namespaces/mcp-system/mcpvirtualservers")
    except Exception as e:
        return None, None, repr(e)
    registrations = [{"registration": r["metadata"]["name"], "prefix": (r.get("spec") or {}).get("prefix", "")}
                     for r in regs.get("items", []) if (r.get("spec") or {}).get("prefix")]
    declared = {"%s/%s" % (v["metadata"].get("namespace", "mcp-system"), v["metadata"]["name"]): vs_tool_names(v)
                for v in vss.get("items", [])}
    return registrations, declared, None


def owning_prefix(name, prefixes):
    """The longest registration prefix a tool name starts with (health_rw_ beats health_)."""
    best = ""
    for p in prefixes:
        if name.startswith(p) and len(p) > len(best):
            best = p
    return best


def vanished_backends(live_names, registrations, declared_names):
    """Registrations a probed virtual server declares tools for, but none of whose
    tools appear in any probed live catalog. A registration no probed virtual
    server lists is unobservable and is skipped, not reported."""
    prefixes = [r["prefix"] for r in registrations]
    live_owners = {owning_prefix(n, prefixes) for n in live_names}
    declared_owners = {owning_prefix(n, prefixes) for n in declared_names}
    return [r for r in registrations
            if r["prefix"] in declared_owners and r["prefix"] not in live_owners]


def virtualserver_fail_open_findings(tool_counts, profiles, declared):
    """The broker FAILS OPEN on a virtual server it doesn't know: an unknown
    X-Mcp-Virtualserver value (typo, VS not yet loaded, controller unable to
    write config) returns the full catalog instead of an error
    (internal/broker/filtered_tools_handler.go applyVirtualServerFilter). The
    edge allowlist keeps a client from sending an unlisted value, but a listed
    virtual server the broker has not loaded still fails open. A scoped profile
    that lists MORE tools than its virtual server declares (or whose virtual
    server doesn't exist) is that failure. Matters most for open-webui, whose
    scope is its read-only boundary. `declared` is None when the k8s read
    failed; the check is then skipped (the registry read reports itself)."""
    if declared is None:
        return []
    findings = []
    for p in profiles:
        vs = p.get("virtualserver")
        n = tool_counts.get(p["name"])
        if not vs or n is None:
            continue
        if vs not in declared:
            reason = "the %s virtual server does not exist" % vs
        elif n > len(declared[vs]):
            reason = "the %s virtual server declares only %d tools" % (vs, len(declared[vs]))
        else:
            continue
        findings.append(
            "%s IS SEEING MORE TOOLS THAN IT SHOULD\n"
            "  What's broken: %s, so %s gets %d tools, not its scoped set. The gateway falls back "
            "to the full catalog when it doesn't know a virtual server.\n"
            "  Likely cause: the MCPVirtualServer is missing or misnamed, or the controller "
            "couldn't write the broker config.\n"
            "  Where to look: kubectl -n mcp-system get mcpvirtualserver %s; "
            "kubectl -n mcp-system logs deploy/mcp-gateway-controller | grep -i error"
            % (consumer_label(p["name"]).upper(), reason, consumer_label(p["name"]), n,
               vs.split("/")[-1])
        )
    return findings


# --------------------------------------------------------------------------
# Edge gates -- one per route in canary-tools.yaml `edge_gates`. The general
# route must refuse every request whose X-Mcp-Virtualserver is not exactly a
# known virtual server; each per-consumer route must serve only its own virtual
# server whatever header the client sends, refuse a wrong path, and refuse a
# request without a valid token.
# --------------------------------------------------------------------------
def edge_probe(token, path, values):
    """POST an MCP initialize to the edge with one X-Mcp-Virtualserver header LINE
    per value (urllib can't repeat a header). A None token sends no
    Authorization header. Returns (status, error)."""
    body = json.dumps({
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": PROTOCOL_VERSION, "capabilities": {},
                   "clientInfo": {"name": "mcp-conformance-probe", "version": "1.0"}},
    }).encode()
    conn = http.client.HTTPSConnection(BROKER_HOST, timeout=HTTP_TIMEOUT,
                                       context=ssl.create_default_context())
    try:
        conn.putrequest("POST", path, skip_accept_encoding=True)
        if token is not None:
            conn.putheader("Authorization", "Bearer %s" % token)
        conn.putheader("Content-Type", "application/json")
        conn.putheader("Accept", "application/json, text/event-stream")
        conn.putheader("Content-Length", str(len(body)))
        for v in values:
            conn.putheader("X-Mcp-Virtualserver", v)
        conn.endheaders(body)
        resp = conn.getresponse()
        resp.read(1024)
        return resp.status, None
    except Exception as e:
        return None, repr(e)
    finally:
        conn.close()


def edge_probe_tools(token, path, values):
    """Open a session and list tools with one X-Mcp-Virtualserver header LINE per
    value (urllib can't repeat a header), as a client that sends two lines would.
    Returns (status, tool_count, error); tool_count is None unless tools/list
    answered. The session is closed before returning."""
    ctx = ssl.create_default_context()

    def post(payload, session_id=None, method="POST"):
        body = json.dumps(payload).encode() if payload else b""
        conn = http.client.HTTPSConnection(BROKER_HOST, timeout=INIT_TIMEOUT, context=ctx)
        try:
            conn.putrequest(method, path, skip_accept_encoding=True)
            if token is not None:
                conn.putheader("Authorization", "Bearer %s" % token)
            conn.putheader("Content-Type", "application/json")
            conn.putheader("Accept", "application/json, text/event-stream")
            conn.putheader("Content-Length", str(len(body)))
            if session_id:
                conn.putheader("Mcp-Session-Id", session_id)
            for v in values:
                conn.putheader("X-Mcp-Virtualserver", v)
            conn.endheaders(body)
            resp = conn.getresponse()
            raw = resp.read().decode(errors="replace")
            return resp.status, {k.lower(): v for k, v in resp.getheaders()}, raw
        finally:
            conn.close()

    session_id = None
    try:
        status, hdrs, _ = post({
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": PROTOCOL_VERSION, "capabilities": {},
                       "clientInfo": {"name": "mcp-conformance-probe", "version": "1.0"}}})
        if status != 200:
            return status, None, None
        session_id = hdrs.get("mcp-session-id")
        if not session_id:
            return status, None, "initialize returned no Mcp-Session-Id header"
        status, _, raw = post({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, session_id)
        if status != 200:
            return status, None, None
        tools = ((_parse_jsonrpc(raw) or {}).get("result") or {}).get("tools")
        return status, (len(tools) if tools is not None else None), None
    except Exception as e:
        return None, None, repr(e)
    finally:
        if session_id:
            try:
                post(None, session_id, method="DELETE")
            except Exception as e:
                log("WARN: edge probe session DELETE failed: %r" % e)


INVALID_TOKEN = "invalid.invalid.invalid"  # well-formed-looking JWT that no issuer signed


def case_token(token, case):
    """The bearer a gate case sends: the probe's own token by default, none for
    `"auth": "none"`, a token no issuer signed for `"auth": "invalid"`."""
    auth = case.get("auth", "bearer")
    if auth == "none":
        return None
    if auth == "invalid":
        return INVALID_TOKEN
    return token


def edge_gate_failures(token, gate, probe=edge_probe, vs_counts=None, floor=0,
                       tools_probe=edge_probe_tools):
    """Cases the edge did not handle as required, as (case, got). A case with
    `expect_vs` must return 200 with exactly that virtual server's tool count
    (from Check A, `vs_counts`); when Check A has no count for it, it must at
    least list fewer tools than the full catalog (`floor`, the union of every
    probed catalog; 0 skips that bound). Any other case must return its own
    `expect_status`, else the gate's (default 404). A case may override the
    gate's `path` and send no or an invalid token (`auth`)."""
    want = gate.get("expect_status", 404)
    vs_counts = vs_counts or {}
    failed = []
    for case in gate.get("cases", []):
        vs = case.get("expect_vs")
        path = case.get("path", gate["path"])
        tok = case_token(token, case)
        if vs:
            status, count, err = tools_probe(tok, path, case["values"])
            if err is not None:
                failed.append((case, "no response (%s)" % err))
            elif status != 200:
                failed.append((case, "HTTP %s" % status))
            elif count is None:
                failed.append((case, "HTTP 200 but no tool list"))
            elif vs in vs_counts and count != vs_counts[vs]:
                failed.append((case, "%d tools, expected %s's %d" % (count, vs, vs_counts[vs])))
            elif vs not in vs_counts and floor and count >= floor:
                failed.append((case, "%d tools, not fewer than the %d-tool catalog" % (count, floor)))
            continue
        status, err = probe(tok, path, case["values"])
        if status != case.get("expect_status", want):
            failed.append((case, "HTTP %s" % status if err is None else "no response (%s)" % err))
    return failed


def edge_gate_findings(token, gate, probe=edge_probe, sleep=time.sleep, vs_counts=None, floor=0,
                       tools_probe=edge_probe_tools):
    """Findings for edge-gate cases that fail twice (one confirm after
    CONFIRM_DELAY_S, so an envoy blip during a rollout stays silent)."""
    if not gate:
        return []
    failed = edge_gate_failures(token, gate, probe, vs_counts, floor, tools_probe)
    if failed:
        sleep(CONFIRM_DELAY_S)
        names = {c["name"] for c, _ in failed}
        gate_again = dict(gate, cases=[c for c in gate["cases"] if c["name"] in names])
        failed = edge_gate_failures(token, gate_again, probe, vs_counts, floor, tools_probe)
    for case, got in failed:
        log("Edge gate [%s]: %s" % (case["name"], got))
    if not failed:
        return []
    route = gate.get("route", "mcp-gateway-internal")
    return [
        "THE GATEWAY'S VIRTUAL-SERVER GATE IS NOT HOLDING (%s)\n"
        "  What's broken: %d request(s) to %s were not handled as required (%s). A client that "
        "drops, spoofs or repeats its virtual-server header could get another consumer's tools or "
        "the whole catalog, or a request without a valid token got in.\n"
        "  Likely cause: the route's rules, header overwrite or path rewrite changed, its "
        "SecurityPolicy is detached, another route now matches this path, or the edge gateway is "
        "unhealthy.\n"
        "  Where to look: kubectl -n mcp-system get httproute %s -o yaml; "
        "kubectl -n mcp-system get securitypolicy; "
        "kubectl -n network get pods -l app.kubernetes.io/name=envoy"
        % (route, len(failed), gate["path"],
           "; ".join("%s: %s" % (c["name"], got) for c, got in failed), route)
    ]


def prefix_presence_findings(vanished):
    findings = []
    for b in vanished:
        name = backend_label(b["registration"])
        health = backend_health(b["registration"])
        if health:
            cause = unhealthy_cause(name, health)
            look = health["look"]
        else:
            cause = ("the gateway dropped the registration during discovery -- known cause is a "
                     "single-entry supportedProtocolVersions on the MCPServerRegistration "
                     "(home-ops#15975/#16001).")
            look = "kubectl -n mcp-system get mcpserverregistration %s -o yaml" % b["registration"]
        findings.append(
            "%s TOOLS HAVE DISAPPEARED\n"
            "  What's broken: none of the %s tools (%s*) show up in the gateway's tool list, "
            "so no consumer can see or call them.\n"
            "  Likely cause: %s\n"
            "  Where to look: %s"
            % (name.upper(), name, b["prefix"], cause, look)
        )
    return findings


# --------------------------------------------------------------------------
# Check B -- real tools/call, scoped to what the profile's OWN live
# tools/list actually contains.
# --------------------------------------------------------------------------
def confirm_retry(token, profile, tool, args, first_err):
    """One in-run confirm retry of a failed canary, on a fresh session so a
    stale pooled connection or wedged session can't fail it twice. Returns
    call_tool's (ok, elapsed, err); on a second failure err carries both."""
    if _confirm_budget[0] <= 0:
        return False, None, "%s (unconfirmed: confirm-retry budget for this run exhausted)" % first_err
    _confirm_budget[0] -= 1
    log("Check B [%s] %s first attempt failed (%s) -- confirming in %ds on a fresh session"
        % (profile["name"], tool, first_err, CONFIRM_DELAY_S))
    time.sleep(CONFIRM_DELAY_S)
    session_id, _, serr = mcp_session(token, profile["path"], sent_header(profile))
    if not session_id:
        return False, None, "%s; confirm retry could not open a session: %s" % (first_err, serr)
    # (tools/list errors on this fresh session don't matter -- we only need it to call one tool)
    ok, elapsed, err = call_tool(
        token, profile["path"], sent_header(profile), session_id, tool, args,
    )
    close_session(token, profile["path"], sent_header(profile), session_id)
    if ok:
        log("Check B [%s] %s recovered on confirm retry -- transient, not reported" % (profile["name"], tool))
        return True, elapsed, None
    return False, elapsed, "%s; confirm retry also failed: %s" % (first_err, err)


def canary_call_findings(token, profile, tools, backends, call_failures):
    live_names = {t.get("name", "") for t in tools}
    for b in backends:
        canary = b.get("canary")
        if not canary:
            continue
        tool = canary["tool"]
        if tool not in live_names:
            continue  # not scoped into this profile -- nothing to test here
        ok, elapsed, err = call_tool(
            token, profile["path"], sent_header(profile),
            profile["_session_id"], tool, canary.get("args", {}),
        )
        if not ok and b["registration"] not in call_failures:
            # Already confirmed broken via another consumer -- don't spend a retry re-proving it.
            ok, elapsed, err = confirm_retry(token, profile, tool, canary.get("args", {}), err)
        if ok:
            log("Check B [%s] %-24s %-35s OK  %.2fs" % (profile["name"], b["registration"], tool, elapsed))
        else:
            entry = call_failures.setdefault(b["registration"], {"tool": tool, "consumers": [], "errors": []})
            entry["consumers"].append(profile["name"])
            entry["errors"].append("[%s] after %.1fs: %s" % (profile["name"], elapsed or 0.0, err))
            log("Check B [%s] %-24s %-35s FAIL %s" % (profile["name"], b["registration"], tool, err))


def render_call_failures(call_failures):
    """One plain-English block per broken backend (not per consumer)."""
    findings = []
    for registration, f in sorted(call_failures.items()):
        name = backend_label(registration)
        cause, look = explain_call_error(name, f["errors"][0])
        health = backend_health(registration)
        if health:
            cause, look = unhealthy_cause(name, health), health["look"]
        findings.append(
            "%s TOOLS ARE FAILING\n"
            "  Who's affected: %s can't use the %s tools.\n"
            "  How we know: a read-only test call (%s) failed twice, %ds apart.\n"
            "  Likely cause: %s\n"
            "  Where to look: %s\n"
            "  Raw error: %s"
            % (name.upper(), join_and([consumer_label(c) for c in f["consumers"]]), name,
               f["tool"], CONFIRM_DELAY_S, cause, look, " | ".join(f["errors"]))
        )
    return findings


# --------------------------------------------------------------------------
# Check D -- a strict 2025-family client: structuredContent must honor the
# outputSchema the 2025 listing advertises.
# --------------------------------------------------------------------------
def structured_output_problem(tool_def, result):
    """What a strict SDK client would reject in this tools/call result, or
    None. Mirrors the SDKs' rule at the top level only: a tool with an
    outputSchema must return structuredContent, as an object, carrying the
    schema's required fields (the SDKs then run full JSON Schema validation;
    the broker-side bug class is a missing or wrong-shape payload)."""
    schema = tool_def.get("outputSchema")
    if not schema:
        return None
    sc = result.get("structuredContent")
    if sc is None:
        return "it advertises an outputSchema but returned no structuredContent"
    if not isinstance(sc, dict):
        return "its structuredContent is a %s, not a JSON object" % type(sc).__name__
    missing = sorted(k for k in (schema.get("required") or []) if k not in sc)
    if missing:
        return "its structuredContent lacks required field(s) %s" % ", ".join(missing)
    return None


def _strict_call(token, profile, tool, args):
    """One canary call on a fresh 2025 session. Returns (result, err)."""
    vs = sent_header(profile)
    session_id, _, err, _ = open_session(token, profile["path"], vs, STRICT_PROTOCOL_VERSION)
    if not session_id:
        return None, err
    ok, _, err, result = call_tool_result(
        token, profile["path"], vs, session_id, tool, args, STRICT_PROTOCOL_VERSION)
    close_session(token, profile["path"], vs, session_id)
    return (result if ok else None), err


def check_d_strict_client(token, profiles, backends):
    profile = next((p for p in profiles if p["name"] == STRICT_PROFILE), None)
    if not profile:
        return ["Check D: consumer profile %r is missing from canary-tools.yaml" % STRICT_PROFILE]
    vs = sent_header(profile)
    label = "%s @%s" % (STRICT_PROFILE, STRICT_PROTOCOL_VERSION)
    session_id, tools, err, negotiated = open_session(token, profile["path"], vs, STRICT_PROTOCOL_VERSION)
    if err or not tools:
        close_session(token, profile["path"], vs, session_id)
        log("Check D [%s] session failed (%s) -- confirming in %ds" % (label, err, CONFIRM_DELAY_S))
        time.sleep(CONFIRM_DELAY_S)
        session_id, tools, err2, negotiated = open_session(token, profile["path"], vs, STRICT_PROTOCOL_VERSION)
        if err2 or not tools:
            close_session(token, profile["path"], vs, session_id)
            return [
                "2025 MCP CLIENTS CAN'T REACH THE TOOL GATEWAY\n"
                "  What's broken: a client speaking MCP %s (the TypeScript/Python SDKs, older "
                "Claude Code) can't open a session, though the %s check passed.\n"
                "  Likely cause: a broker regression on its 2025 code path (Router202511).\n"
                "  Where to look: kubectl -n mcp-system logs deploy/mcp-gateway | grep -i 2025\n"
                "  Raw error: %s; confirm retry: %s" % (STRICT_PROTOCOL_VERSION, PROTOCOL_VERSION, err, err2)
            ]
    if negotiated != STRICT_PROTOCOL_VERSION:
        close_session(token, profile["path"], vs, session_id)
        return [
            "THE GATEWAY NO LONGER SPEAKS MCP %s\n"
            "  What's broken: asked for %s, the broker answered %r. A client that only "
            "supports 2025 versions (the TypeScript/Python SDKs before 2026) disconnects.\n"
            "  Likely cause: a broker upgrade dropped the 2025 protocol family.\n"
            "  Where to look: the Kuadrant/mcp-gateway release notes for the running broker image"
            % (STRICT_PROTOCOL_VERSION, STRICT_PROTOCOL_VERSION, negotiated)
        ]
    defs = {t.get("name", ""): t for t in tools}
    with_schema = sum(1 for t in tools if t.get("outputSchema"))
    log("Check D [%s]: %d tools, %d with an outputSchema" % (label, len(tools), with_schema))
    findings = []
    for b in backends:
        canary = b.get("canary")
        if not canary or not defs.get(canary["tool"], {}).get("outputSchema"):
            continue
        tool, args = canary["tool"], canary.get("args", {})
        ok, _, err, result = call_tool_result(
            token, profile["path"], vs, session_id, tool, args, STRICT_PROTOCOL_VERSION)
        if not ok:
            log("Check D [%s] %-35s skipped: call failed (Check B owns that): %s" % (label, tool, err))
            continue
        problem = structured_output_problem(defs[tool], result)
        if problem:
            log("Check D [%s] %s %s -- confirming in %ds on a fresh session"
                % (label, tool, problem, CONFIRM_DELAY_S))
            time.sleep(CONFIRM_DELAY_S)
            result2, err2 = _strict_call(token, profile, tool, args)
            problem = structured_output_problem(defs[tool], result2) if result2 is not None else None
            if result2 is None:
                log("Check D [%s] %s confirm call failed (%s) -- not reported" % (label, tool, err2))
        if problem:
            name = backend_label(b["registration"])
            findings.append(
                "%s TOOLS BREAK STRICT MCP CLIENTS\n"
                "  Who's affected: clients on MCP %s that validate results (the TypeScript and "
                "Python SDKs) reject every %s call whose tool advertises an output schema.\n"
                "  How we know: %s returned a result a strict client rejects, twice, %ds apart: %s.\n"
                "  Likely cause: the gateway is serving 2025 clients an outputSchema the backend "
                "doesn't honor on 2025 (the home-ops#15717 / Kuadrant/mcp-gateway#1695 class), "
                "or the backend's own schema and payload disagree.\n"
                "  Where to look: compare the tool's outputSchema in a 2025 vs a 2026 tools/list; "
                "kubectl -n mcp-system logs deploy/mcp-gateway | grep -i outputschema"
                % (name.upper(), STRICT_PROTOCOL_VERSION, name, tool, CONFIRM_DELAY_S, problem)
            )
            log("Check D [%s] %-35s FAIL %s" % (label, tool, problem))
        else:
            log("Check D [%s] %-35s OK" % (label, tool))
    close_session(token, profile["path"], vs, session_id)
    return findings


# --------------------------------------------------------------------------
# Check C -- kagent controller RemoteMCPServer discovery staleness vs the
# live MCPVirtualServer declared tool count. Pure k8s-API read, no HTTP to
# the broker -- this class lives one layer above it.
# --------------------------------------------------------------------------
K8S_RETRIES = 3          # attempts for a throttled or 5xx API read
K8S_RETRY_MAX_WAIT = 5   # seconds; caps the server's Retry-After


def k8s_get(path):
    """GET a k8s API path. A 429 (API Priority and Fairness throttling) or 5xx is
    retried, honouring Retry-After up to K8S_RETRY_MAX_WAIT: one throttled read
    failed a whole run on 2026-12-13 although the run's container restart passed."""
    token_path = "/var/run/secrets/kubernetes.io/serviceaccount/token"
    ca_path = "/var/run/secrets/kubernetes.io/serviceaccount/ca.crt"
    with open(token_path) as f:
        tok = f.read().strip()
    ctx = ssl.create_default_context(cafile=ca_path)
    req = urllib.request.Request(
        "https://kubernetes.default.svc%s" % path,
        headers={"Authorization": "Bearer %s" % tok, "Accept": "application/json"},
    )
    for attempt in range(1, K8S_RETRIES + 1):
        try:
            with urllib.request.urlopen(req, timeout=10, context=ctx) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            if attempt == K8S_RETRIES or not (e.code == 429 or e.code >= 500):
                raise
            try:
                wait = float(e.headers.get("Retry-After") or attempt)
            except ValueError:
                wait = attempt
            time.sleep(min(max(wait, 0.5), K8S_RETRY_MAX_WAIT))


def unsettled_nodes():
    """Nodes that are NotReady now, or whose Ready condition changed within
    NODE_SETTLE_S, as 'name (state since HH:MM)'. Empty list = cluster settled.
    Best-effort: if the node list can't be read, report settled so a real
    failure still emails."""
    try:
        nodes = k8s_get("/api/v1/nodes").get("items", [])
    except Exception as e:
        log("WARN: node list failed (%r); treating cluster as settled" % e)
        return []
    now = time.time()
    out = []
    for n in nodes:
        ready = next((c for c in n.get("status", {}).get("conditions", []) if c.get("type") == "Ready"), None)
        if not ready:
            continue
        try:
            since = calendar.timegm(time.strptime(ready["lastTransitionTime"], "%Y-%m-%dT%H:%M:%SZ"))
        except Exception:
            since = now
        if ready.get("status") != "True" or now - since < NODE_SETTLE_S:
            out.append("%s (%s since %s)" % (
                n["metadata"]["name"].split(".")[0],
                "Ready" if ready.get("status") == "True" else "NOT Ready",
                time.strftime("%H:%M %Z", time.localtime(since))))
    return out


def report(subject, body):
    """Email the findings unless a node event is in progress -- then log and hold."""
    unsettled = unsettled_nodes()
    if unsettled:
        log("HELD (no email) -- node event within the last %dm: %s. Failures above are "
            "most likely a symptom; the next run after the nodes settle reports anything still broken."
            % (NODE_SETTLE_S // 60, ", ".join(unsettled)))
        return
    try:
        notify_email(subject, body)
    except Exception as e:
        log("WARN: notify-mcp delivery failed: %r" % e)


# --------------------------------------------------------------------------
# Backend pod health -- read the backend's own pods so a finding names the
# real cause. Registration -> HTTPRoute -> Service selector -> pods, plus
# metrics.k8s.io for memory. Backends live in mcp-system, ai and media; the
# SA has read RBAC in each (../app/rbac.yaml, ../config-ai, ../config-media).
# --------------------------------------------------------------------------
MEM_PRESSURE_RATIO = 0.85  # working set / limit at which the pod is "at its limit"
RECENT_TERMINATION_S = 2 * 3600
_QUANTITY_SUFFIXES = [("Ki", 2**10), ("Mi", 2**20), ("Gi", 2**30), ("Ti", 2**40),
                      ("k", 10**3), ("M", 10**6), ("G", 10**9), ("T", 10**12)]


def parse_bytes(quantity):
    q = str(quantity)
    for suffix, mult in _QUANTITY_SUFFIXES:
        if q.endswith(suffix):
            return float(q[:-len(suffix)]) * mult
    return float(q)


def _ago(seconds):
    minutes = int(seconds // 60)
    return "%d min ago" % minutes if minutes < 120 else "%dh ago" % (minutes // 60)


def backend_pods(registration):
    """(namespace, [pod objects]) behind one MCPServerRegistration."""
    reg = k8s_get("/apis/mcp.kuadrant.io/v1/namespaces/mcp-system/mcpserverregistrations/%s" % registration)
    route_name = reg["spec"]["targetRef"]["name"]
    route = k8s_get("/apis/gateway.networking.k8s.io/v1/namespaces/mcp-system/httproutes/%s" % route_name)
    ref = route["spec"]["rules"][0]["backendRefs"][0]
    ns = ref.get("namespace", "mcp-system")
    selector = k8s_get("/api/v1/namespaces/%s/services/%s" % (ns, ref["name"]))["spec"].get("selector") or {}
    if not selector:
        return ns, None  # selector-less Service: can't map to pods
    query = urllib.parse.urlencode({"labelSelector": ",".join("%s=%s" % kv for kv in sorted(selector.items()))})
    return ns, k8s_get("/api/v1/namespaces/%s/pods?%s" % (ns, query)).get("items") or []


def memory_pressure_notes(ns, pod):
    name = pod["metadata"]["name"]
    limits = {}
    for c in (pod.get("spec") or {}).get("containers") or []:
        limit = ((c.get("resources") or {}).get("limits") or {}).get("memory")
        if limit:
            limits[c["name"]] = parse_bytes(limit)
    if not limits:
        return []
    usage = k8s_get("/apis/metrics.k8s.io/v1beta1/namespaces/%s/pods/%s" % (ns, name))
    notes = []
    for c in usage.get("containers") or []:
        limit = limits.get(c.get("name"))
        used = parse_bytes((c.get("usage") or {}).get("memory", 0))
        if limit and used >= MEM_PRESSURE_RATIO * limit:
            notes.append("pod %s is at %d of its %d MiB memory limit (%d%%) -- it is running out of "
                         "memory and will be OOM-killed" % (name, used / 2**20, limit / 2**20, 100 * used / limit))
    return notes


def backend_health(registration):
    """{"notes": [...], "look": str} when the backend's pods are unhealthy,
    else None. Never raises: a lookup error is logged and returns None so
    the caller keeps its generic text."""
    try:
        ns, pods = backend_pods(registration)
    except Exception as e:
        log("WARN: pod-health lookup for %s failed: %r" % (registration, e))
        return None
    if pods is None:
        return None
    if not pods:
        return {"notes": ["no pod is running behind it"],
                "look": "kubectl -n %s get deploy,statefulset,pods   (why is it scaled down or not scheduling?)" % ns}
    now = time.time()
    notes = []
    for pod in pods:
        name = pod["metadata"]["name"]
        status = pod.get("status") or {}
        if not any(c.get("type") == "Ready" and c.get("status") == "True" for c in status.get("conditions") or []):
            notes.append("pod %s is not Ready (phase %s)" % (name, status.get("phase")))
        for cs in status.get("containerStatuses") or []:
            waiting = (cs.get("state") or {}).get("waiting") or {}
            if waiting.get("reason"):
                notes.append("pod %s is waiting: %s" % (name, waiting["reason"]))
            term = (cs.get("lastState") or {}).get("terminated") or {}
            if term.get("finishedAt"):
                age = now - calendar.timegm(time.strptime(term["finishedAt"], "%Y-%m-%dT%H:%M:%SZ"))
                if age < RECENT_TERMINATION_S:
                    notes.append("pod %s was %s %s and restarted" % (name, term.get("reason") or "terminated", _ago(age)))
        try:
            notes += memory_pressure_notes(ns, pod)
        except Exception as e:
            log("WARN: memory lookup for %s/%s failed: %r" % (ns, name, e))
    if not notes:
        return None
    pod = pods[0]["metadata"]["name"]
    return {"notes": notes,
            "look": "kubectl -n %s describe pod %s   (then: kubectl -n %s logs %s --previous)" % (ns, pod, ns, pod)}


def unhealthy_cause(name, health):
    return "the %s MCP server pod itself is unhealthy: %s." % (name, "; ".join(health["notes"]))


def check_c_kagent_discovery_staleness(vanished):
    try:
        rms = k8s_get("/apis/api.kagent.dev/v1alpha3/namespaces/ai/remotemcpservers/mcp-gateway")
        vs = k8s_get("/apis/mcp.kuadrant.io/v1/namespaces/mcp-system/mcpvirtualservers/kagent")
    except Exception as e:
        return ["Check C: could not read RemoteMCPServer(ai/mcp-gateway) or "
                "MCPVirtualServer(mcp-system/kagent) via the k8s API: %r "
                "(RBAC/connectivity issue in this checker, not a tool outage)" % e]

    declared_tools = [t if isinstance(t, str) else (t or {}).get("name", "")
                      for t in (vs.get("spec") or {}).get("tools") or []]
    declared = len(declared_tools)
    # Declared tools of backends Check A found missing from the catalog: kagent
    # re-discovering while they're gone sees fewer tools, which is not staleness.
    vanished_prefixes = tuple(b["prefix"] for b in vanished)
    explained = sum(1 for t in declared_tools if vanished_prefixes and t.startswith(vanished_prefixes))
    conditions = (rms.get("status") or {}).get("conditions") or []
    message = conditions[-1].get("message", "") if conditions else ""
    discovered_count = (rms.get("status") or {}).get("discoveredTools")
    if isinstance(discovered_count, list):
        discovered_count = len(discovered_count)
    if discovered_count is None:
        m = re.search(r"(\d+)\s+MCP tools", message)
        discovered_count = int(m.group(1)) if m else None

    log("Check C: RemoteMCPServer(ai/mcp-gateway) discovered=%s declared=%s message=%r"
        % (discovered_count, declared, message[:120]))

    if discovered_count is None:
        return ["Check C: could not determine RemoteMCPServer(ai/mcp-gateway)'s discovered tool "
                "count from status.discoveredTools or the condition message (%r) -- CRD shape may "
                "have changed, update check_c_kagent_discovery_staleness()" % message[:200]]
    if discovered_count < declared - explained:
        return [
            "KAGENT AGENTS HAVE A STALE TOOL LIST\n"
            "  What's broken: the kagent agents only know about %d of the %d tools they should "
            "have, so the missing ones are invisible to them (everything else keeps working).\n"
            "  Likely cause: the kagent controller's cached tool list hasn't caught up. It "
            "normally re-discovers on its own within ~15 min; if this email repeats on the next "
            "runs, the cache froze (known bug, home-ops#15962).\n"
            "  Fix (only if it repeats): bump spec.description in "
            "kubernetes/apps/ai/kagent/app/remotemcpserver-mcp-gateway.yaml and merge -- that "
            "forces re-discovery." % (discovered_count, declared)
        ]
    if discovered_count < declared:
        log("Check C: shortfall of %d is the declared tools of backend(s) Check A found missing (%s) "
            "-- kagent re-discovered while they were gone; reported there, not as a stale cache"
            % (declared - discovered_count, ", ".join(b["registration"] for b in vanished)))
    return []


# --------------------------------------------------------------------------
# notify-mcp
# --------------------------------------------------------------------------
def notify_email(subject, body):
    data = json.dumps({"subject": subject, "body": body, "agent": AGENT_NAME}).encode()
    req = urllib.request.Request(NOTIFY_URL, data=data, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.getcode()


def main():
    with open(CANARY_FILE) as f:
        manifest = json.load(f)
    profiles = manifest["consumer_profiles"]
    backends = manifest["backends"]

    try:
        token = mint_token_with_retry()
    except CredentialRejected as e:
        body = (
            "MCP PROBE CAN'T LOG IN (credential rejected)\n"
            "  What's broken: Authelia refused the mcp-conformance client credential, so this probe "
            "can't test anything. Each consumer's rotator uses its own client, so they are not "
            "necessarily affected -- check their latest jobs before assuming an outage.\n"
            "  Likely cause: the client secret was rotated or the Authelia OIDC client changed.\n"
            "  Where to look: kubectl -n mcp-system get externalsecret mcp-conformance-authelia-client; "
            "kubectl -n mcp-system get jobs | grep jwt-rotator; Authelia logs for client 'mcp-conformance'.\n"
            "  Raw error: %s" % e)
        log("FATAL: %s" % body)
        report("MCP probe can't log in: Authelia rejected the client credential", body)
        sys.exit(1)
    except Exception as e:
        body = (
            "SSO (AUTHELIA) TOKEN ENDPOINT IS DOWN\n"
            "  What's broken: this probe couldn't get a token in %d tries over ~%ds, so the MCP "
            "gateway wasn't tested. Anything logging in through Authelia is likely failing too.\n"
            "  Likely cause: Authelia or its Postgres cluster is unhealthy (a CNPG failover "
            "returns 500/503 until it completes).\n"
            "  Where to look: kubectl -n auth get pods; kubectl -n databases get cluster postgres-authelia\n"
            "  Raw error: %s" % (len(MINT_RETRY_DELAYS_S) + 1, sum(MINT_RETRY_DELAYS_S), e))
        log("FATAL: %s" % body)
        report("SSO token endpoint down: MCP probe couldn't run", body)
        sys.exit(1)

    findings = []
    call_failures = {}  # registration -> {tool, consumers, errors}; rendered once per backend
    vanished = []  # registrations absent from every probed catalog (Check A)
    tool_counts = {}  # profile name -> live tools/list size (Check A)
    live_names = set()  # every tool name seen in any probed catalog (Check A)

    for profile in profiles:
        session_id, tools, err = mcp_session(token, profile["path"], sent_header(profile))
        if err or tools is None:
            findings.append(
                "%s CAN'T REACH THE TOOL GATEWAY\n"
                "  What's broken: every gateway tool is unavailable to %s.\n"
                "  Likely cause: the MCP gateway (or its virtual server for this consumer) is down "
                "or rejecting the login.\n"
                "  Where to look: kubectl -n mcp-system get pods | grep mcp-gateway\n"
                "  Raw error: %s (path=%s virtualserver=%s)"
                % (consumer_label(profile["name"]).upper(), consumer_label(profile["name"]), err,
                   profile["path"], profile.get("virtualserver"))
            )
            log("Check A [%s] SESSION FAILED: %s" % (profile["name"], err))
            close_session(token, profile["path"], sent_header(profile), session_id)
            continue

        log("Check A [%s]: session established, %d tools live" % (profile["name"], len(tools)))
        tool_counts[profile["name"]] = len(tools)
        live_names.update(t.get("name", "") for t in tools)

        profile["_session_id"] = session_id
        canary_call_findings(token, profile, tools, backends, call_failures)
        close_session(token, profile["path"], sent_header(profile), session_id)

    registrations, declared, registry_err = read_registry()
    if registry_err:
        findings.append(
            "Check A: could not read the MCPServerRegistrations/MCPVirtualServers via the k8s API: %s "
            "(RBAC/connectivity issue in this checker, not a tool outage); the vanished-backend and "
            "fail-open checks did not run" % registry_err)
    else:
        # Only profiles whose session opened: a failed one has no live tools to compare.
        probed_declared = [n for p in profiles if p.get("virtualserver") and p["name"] in tool_counts
                           for n in declared.get(p["virtualserver"], [])]
        vanished = vanished_backends(live_names, registrations, probed_declared)
        findings += prefix_presence_findings(vanished)
    findings += virtualserver_fail_open_findings(tool_counts, profiles, declared)
    vs_counts = {p["virtualserver"]: tool_counts[p["name"]] for p in profiles
                 if p.get("virtualserver") and p["name"] in tool_counts}
    for gate in manifest.get("edge_gates") or []:
        findings += edge_gate_findings(token, gate, vs_counts=vs_counts, floor=len(live_names))
    findings += render_call_failures(call_failures)
    findings += check_c_kagent_discovery_staleness(vanished)
    findings += check_d_strict_client(token, profiles, backends)

    if findings:
        body = "\n\n".join(findings)
        log("FAIL -- %d finding(s)" % len(findings))
        log(body)
        if call_failures and len(findings) == len(call_failures):
            subject = "MCP tools failing: %s" % ", ".join(backend_label(r) for r in sorted(call_failures))
        else:
            subject = "MCP tool gateway: %d problem(s) need a look" % len(findings)
        report(subject, body)
        sys.exit(1)

    log("PASS -- %d consumer profile(s), %d backend(s), 0 findings. Silent (no email)." % (len(profiles), len(backends)))
    sys.exit(0)


if __name__ == "__main__":
    main()
