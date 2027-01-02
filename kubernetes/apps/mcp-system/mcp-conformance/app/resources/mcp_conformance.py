#!/usr/bin/env python3
"""mcp_conformance.py -- Phase 1 MCP federation conformance harness (mcp-platform).

Probes the Kuadrant mcp-gateway broker through the SAME public ingress path,
auth mechanism, and per-consumer X-Mcp-Virtualserver scoping that each real
consumer (kagent, laptop Claude, Open WebUI, the claude-jobs CronJobs) actually uses -- never a
cluster-internal shortcut (docs/src/mcp_gateway_access_design.md Decision
1b). The whole point: "tools/list said healthy, tools/call was dead" was the
signature behind two real 2026-11-17 incidents, both invisible to CR status
and only found by rolling to prod and watching a real call fail. This job
automates that watch.

Six check types:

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
    /openwebui/mcp, /claude-jobs/mcp), which SETS X-Mcp-Virtualserver
    server-side; its gate sends
    a spoofed header and two header lines and requires exactly that route's own
    tool count, a wrong path and requires 404, and no or an invalid token and
    requires 401. The general /mcp route was removed (stage 2 step 7); one
    more gate sends /mcp and /mcp/stateful with a valid token and header and
    requires 404, so a route that serves /mcp again is caught.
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

  Check E -- stage 3 call-time authorization (mcp-gateway/app/
    authorizationpolicy-tool-authz.yaml, dry-run). E1: one negative control
    per route (authz_negative_controls), a read-only tool OUTSIDE that
    consumer's virtual server sent with spoofed consumer/server/tool headers
    naming an allowed pair, must be shadow-denied by that consumer's policy
    (403 RBAC once enforced). E2: no Check B canary may be shadow-denied.
    E3: discover_tools' tool->server attribution must match the generator's
    prefix rule. Verdicts come from the Istio gateway span of each call, read
    from Tempo by the trace ID this probe chose (traceparent). A failing
    verdict is confirmed once; Tempo unreachable = skipped, logged, no mail.
    docs/src/mcp_gateway_access_design.md "Call-time authorization (stage 3)".

  Check F -- the enforced deny (mcp-gateway/app/
    authorizationpolicy-tool-authz-enforced.yaml, NOT dry-run). For every
    tool in enforced-deny.json (generated from
    tools/mcp-tool-authz-enforced-deny.yaml), on every consumer route whose
    session opened in Check A: tools/call with arguments {} must get 403
    "RBAC: access denied". Anything else means the deny no longer holds
    ("enforced deny not effective"). Arguments {} are harmless if it does
    not: the deny list records, per tool, where the backend refuses {}
    before the tool acts. The same call also proves the tool is still in
    its backend's catalog, which no tools/list can show (no virtual server
    lists a denied tool): the router answers a name it can't resolve itself
    ("Tool not found") before the RBAC filter runs, so only a resolved
    tool can get the 403. "Tool not found" while the backend still serves
    other tools means upstream renamed or removed it, and a renamed tool is
    callable by anyone who knows the new name. A failure is confirmed once
    on a fresh session; it is not held by the previous-run gate.
    docs/src/mcp_gateway_access_design.md "Enforced deny ahead of stage 4".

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

Upstream-rollout hold: a canary-tools.yaml backend may name the app its MCP
server calls (`upstream`: namespace + pod label selector). A Check B failure
on such a backend is logged and NOT emailed while that app has a pod younger
than UPSTREAM_SETTLE_S or terminating -- a rollout in progress. The gate is
pod age, not Ready state, so an app that crash-loops longer than that still
reports. 2026-12-15: a Renovate paperless-ngx bump recreated the
single-replica paperless-0 (unreachable 11:11-11:15 ET); paperless_list_tags
failed twice 5s apart and emailed although the restart was routine and the
paperless-mcp pod itself was healthy. Each upstream namespace needs pod list
RBAC (../config-<namespace>).

Backend pod state: every Check B failure (and every vanished backend) names
the backend's pods and their state -- phase, Ready, restarts, uptime -- so a
failure triages itself: a healthy, long-running pod points at the app or the
federation path, a restarting or unready one at the pod. A backend whose pods
live in a namespace where the probe has no pod list RBAC names them in
canary-tools.yaml (`pods`: namespace + names) and gets a resourceNames-scoped
`get` Role there instead (../config-<namespace>). 2026-12-20: the esphome
backend moved to the Device Builder's own MCP endpoint in `home`, where the
probe had no RBAC, so its failures carried no pod detail at all.

Previous-run gate: a Check B failure emails only if the same backend also
failed on the previous run, so any backend down for less than one cron
interval stays silent with no per-backend config: an in-place app restart,
a reschedule, a slow cold start. 2026-12-16: Home Assistant restarted itself
at 12:59:49 ET; the 13:00 canary ran while its ha_mcp_tools component was
still loading ("ha_mcp_tools/info is not registered"), failed twice 5s apart
and emailed; it passed two minutes later. The `upstream` hold above could
not see it: the container restarted inside the same, hours-old pod. The
failing set is kept in the STATE_CONFIGMAP ConfigMap (Flux creates it once,
the probe owns its data). If the state can't be read, failures email
straight away: a broken state store must never bury a real outage.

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
DENY_FILE = os.environ.get("DENY_FILE", "/app/enforced-deny.json")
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
# Hold a backend's Check B failure while a pod of the app behind it is younger
# than this (or terminating): a rollout in progress. Same window as NODE_SETTLE_S.
UPSTREAM_SETTLE_S = 20 * 60
# Previous-run gate state: the registrations whose Check B failed last run.
STATE_NAMESPACE = "mcp-system"
STATE_CONFIGMAP = "mcp-conformance-state"
STATE_KEY = "check-b.json"
# A previous run older than this (two 15m cron intervals plus slack) doesn't
# count: a missed tick restarts the count instead of pairing unrelated failures.
STATE_MAX_AGE_S = 40 * 60
# Waits between token-mint attempts on a 5xx/timeout (3 attempts, ~45s total).
MINT_RETRY_DELAYS_S = (15, 30)
PROBE_USER_AGENT = "mcp-conformance-probe"
# registration -> {"namespace": ns, "names": [pod, ...]} from canary-tools.yaml
# backends[].pods. Such a backend's pods are read by name (RBAC `get` scoped by
# resourceNames) instead of route -> Service -> selector -> pod list, which
# would need list on every pod in that namespace. Filled in by main().
NAMED_PODS = {}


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
    "claude-jobs": "the unattended Claude Code CronJobs",
}


def consumer_label(profile_name: str) -> str:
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
    # A fixed User-Agent: the stage 3 soak query filters the probe's own
    # (deliberate) shadow denies out by it. Never an authorization input.
    h.setdefault("User-Agent", PROBE_USER_AGENT)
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


def call_tool(token, path, vs_header, session_id, tool, args, extra_headers=None):
    ok, elapsed, err, _ = call_tool_result(token, path, vs_header, session_id, tool, args,
                                           extra_headers=extra_headers)
    return ok, elapsed, err


def call_tool_result(token, path, vs_header, session_id, tool, args, protocol_version=None,
                     extra_headers=None):
    """call_tool, also returning the tools/call result object (None on failure).
    extra_headers: sent as-is (a traceparent, or Check E's spoofed headers)."""
    url = "https://%s%s" % (BROKER_HOST, path)
    headers = dict(extra_headers or {})
    headers.update({"Authorization": "Bearer %s" % token, "Mcp-Session-Id": session_id})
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
    (internal/broker/filtered_tools_handler.go applyVirtualServerFilter). Each
    consumer route sets its own value, so a client can't send an unlisted one,
    but a virtual server the broker has not loaded still fails open. A scoped profile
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
# Edge gates -- one per route in canary-tools.yaml `edge_gates`. Each
# per-consumer route must serve only its own virtual server whatever header the
# client sends, refuse a wrong path, and refuse a request without a valid
# token. The removed general /mcp route must stay gone (404).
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
    route = gate.get("route", "unnamed route")
    look = gate.get("look") or ("kubectl -n mcp-system get httproute %s -o yaml; "
                                "kubectl -n mcp-system get securitypolicy" % route)
    return [
        "THE GATEWAY'S VIRTUAL-SERVER GATE IS NOT HOLDING (%s)\n"
        "  What's broken: %d request(s) to %s were not handled as required (%s). A client that "
        "drops, spoofs or repeats its virtual-server header could get another consumer's tools or "
        "the whole catalog, or a request without a valid token got in.\n"
        "  Likely cause: the route's rules, header overwrite or path rewrite changed, its "
        "SecurityPolicy is detached, another route now matches this path, or the edge gateway is "
        "unhealthy.\n"
        "  Where to look: %s; "
        "kubectl -n network get pods -l app.kubernetes.io/name=envoy"
        % (route, len(failed), gate["path"],
           "; ".join("%s: %s" % (c["name"], got) for c, got in failed), look)
    ]


def prefix_presence_findings(vanished):
    findings = []
    for b in vanished:
        name = backend_label(b["registration"])
        health = backend_health(b["registration"])
        if health and health["notes"]:
            cause = unhealthy_cause(name, health)
            look = health["look"]
        else:
            cause = ("the gateway dropped the registration during discovery, and the broker log "
                     "says why. Known causes: the backend refused the broker's initialize "
                     "(Unauthorized: a missing or expired credential, or an app upgrade that "
                     "changed its MCP endpoint, home-ops#17320), or a single-entry "
                     "supportedProtocolVersions on the MCPServerRegistration "
                     "(home-ops#15975/#16001).")
            look = ("kubectl -n mcp-system logs deploy/mcp-gateway --since=1h | "
                    "grep 'upstream connection failure' | grep %s; "
                    "kubectl -n mcp-system get mcpserverregistration %s -o yaml"
                    % (b["registration"], b["registration"]))
        findings.append(
            "%s TOOLS HAVE DISAPPEARED\n"
            "  What's broken: none of the %s tools (%s*) show up in the gateway's tool list, "
            "so no consumer can see or call them.\n"
            "  Likely cause: %s\n"
            "  Where to look: %s%s"
            % (name.upper(), name, b["prefix"], cause, look, pod_state_line(health))
        )
    return findings


def pod_state_line(health):
    """'\n  Backend pods: ...' for a finding, or '' when the pods are unknown."""
    if not health or not health.get("state"):
        return ""
    return "\n  Backend pods: %s" % health["state"]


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
        trace_id, traceparent = new_traceparent()
        ok, elapsed, err = call_tool(
            token, profile["path"], sent_header(profile),
            profile["_session_id"], tool, canary.get("args", {}),
            extra_headers={"traceparent": traceparent},
        )
        # Check E reads this call's gateway span later: a legitimate canary must
        # never be one the stage 3 policy would deny.
        _traced.append({"kind": "canary", "profile": profile["name"], "tool": tool,
                        "args": canary.get("args", {}), "trace_id": trace_id})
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


def render_call_failures(call_failures, now=None):
    """One plain-English block per broken backend (not per consumer)."""
    findings = []
    now = time.time() if now is None else now
    for registration, f in sorted(call_failures.items()):
        name = backend_label(registration)
        how = "failed twice, %ds apart" % CONFIRM_DELAY_S
        if f.get("previous_run"):
            how += ", and also failed on the previous run %d min earlier" % round((now - f["previous_run"]) / 60)
        cause, look = explain_call_error(name, f["errors"][0])
        health = backend_health(registration)
        if health and health["notes"]:
            cause, look = unhealthy_cause(name, health), health["look"]
        findings.append(
            "%s TOOLS ARE FAILING\n"
            "  Who's affected: %s can't use the %s tools.\n"
            "  How we know: a read-only test call (%s) %s.\n"
            "  Likely cause: %s\n"
            "  Where to look: %s%s\n"
            "  Raw error: %s"
            % (name.upper(), join_and([consumer_label(c) for c in f["consumers"]]), name,
               f["tool"], how, cause, look, pod_state_line(health), " | ".join(f["errors"]))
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
    failed a whole run on 2026-12-13 although the run's container restart passed.
    A connection-level URLError (DNS lookup, refused, timeout) is retried too: one
    failed `kubernetes.default.svc` lookup mailed a checker failure on 2026-12-19
    while the same run's other lookups and the next run were fine."""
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
        except urllib.error.URLError:
            if attempt == K8S_RETRIES:
                raise
            time.sleep(attempt)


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


def rolling_upstream(upstream, now=None):
    """Pods of the app behind a backend that show a rollout in progress --
    younger than UPSTREAM_SETTLE_S, or terminating -- as 'ns/pod (...)'. Empty
    list = settled. Best-effort: if the pods can't be read, report settled so a
    real failure still emails."""
    ns = upstream["namespace"]
    query = urllib.parse.urlencode({"labelSelector": upstream["selector"]})
    try:
        pods = k8s_get("/api/v1/namespaces/%s/pods?%s" % (ns, query)).get("items") or []
    except Exception as e:
        log("WARN: upstream pod list for %s (%s) failed (%r); treating it as settled"
            % (ns, upstream["selector"], e))
        return []
    now = time.time() if now is None else now
    out = []
    for pod in pods:
        meta = pod.get("metadata") or {}
        name = "%s/%s" % (ns, meta.get("name"))
        if meta.get("deletionTimestamp"):
            out.append("%s (terminating)" % name)
            continue
        try:
            created = calendar.timegm(time.strptime(meta["creationTimestamp"], "%Y-%m-%dT%H:%M:%SZ"))
        except Exception:
            continue
        if now - created < UPSTREAM_SETTLE_S:
            out.append("%s (created %s)" % (name, time.strftime("%H:%M %Z", time.localtime(created))))
    return out


def hold_rolling_upstreams(call_failures, backends, rolling=rolling_upstream):
    """Remove (and log) each Check B failure whose backend's upstream app is
    mid-rollout. A failure that outlasts the rollout reports on a later run."""
    upstreams = {b["registration"]: b.get("upstream") for b in backends}
    for registration in sorted(call_failures):
        upstream = upstreams.get(registration)
        if not upstream:
            continue
        pods = rolling(upstream)
        if pods:
            log("HELD %s (no email) -- the app behind it is mid-rollout: %s. A failure that outlasts "
                "the rollout reports on a later run. Errors: %s"
                % (backend_label(registration), ", ".join(pods), " | ".join(call_failures[registration]["errors"])))
            del call_failures[registration]


def k8s_merge_patch(path, body):
    """PATCH a k8s API path with a JSON merge patch. No retry: a missed state
    write only delays the next email by one run."""
    with open("/var/run/secrets/kubernetes.io/serviceaccount/token") as f:
        tok = f.read().strip()
    ctx = ssl.create_default_context(cafile="/var/run/secrets/kubernetes.io/serviceaccount/ca.crt")
    req = urllib.request.Request(
        "https://kubernetes.default.svc%s" % path, data=json.dumps(body).encode(), method="PATCH",
        headers={"Authorization": "Bearer %s" % tok, "Content-Type": "application/merge-patch+json"},
    )
    with urllib.request.urlopen(req, timeout=10, context=ctx) as r:
        return json.loads(r.read().decode())


def _state_path():
    return "/api/v1/namespaces/%s/configmaps/%s" % (STATE_NAMESPACE, STATE_CONFIGMAP)


def load_previous_failures(now):
    """(registrations whose Check B failed on the previous run, that run's epoch).
    No usable previous run = (set(), None). Unreadable state = None, and the
    caller then emails without the gate."""
    try:
        cm = k8s_get(_state_path())
        state = json.loads((cm.get("data") or {}).get(STATE_KEY) or "{}")
    except Exception as e:
        log("WARN: previous-run state %s/%s unreadable (%r); Check B failures email without the gate"
            % (STATE_NAMESPACE, STATE_CONFIGMAP, e))
        return None
    run = state.get("run")
    if not isinstance(run, (int, float)) or not 0 <= now - run <= STATE_MAX_AGE_S:
        return set(), None
    return set(state.get("failing") or []), run


def save_failures(failing, now):
    """Record this run's failing registrations. Best-effort: logged on error."""
    try:
        k8s_merge_patch(_state_path(), {"data": {STATE_KEY: json.dumps(
            {"run": int(now), "failing": sorted(failing)})}})
    except Exception as e:
        log("WARN: could not save previous-run state %s/%s: %r" % (STATE_NAMESPACE, STATE_CONFIGMAP, e))


def hold_first_failures(call_failures, previous):
    """Remove (and log) each Check B failure that did not also fail on the
    previous run; stamp the rest with that run's time for the email. previous
    None (state unreadable) keeps every failure."""
    if previous is None:
        return
    failing, run = previous
    for registration in sorted(call_failures):
        if registration in failing:
            call_failures[registration]["previous_run"] = run
            continue
        log("HELD %s (no email) -- first failing run; it emails if the next run fails too. Errors: %s"
            % (backend_label(registration), " | ".join(call_failures[registration]["errors"])))
        del call_failures[registration]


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
    """(namespace, [pod objects]) behind one MCPServerRegistration. A backend
    with named pods (NAMED_PODS) is read pod by pod; a named pod that does not
    exist is left out, so "no pod" shows up as an empty list."""
    named = NAMED_PODS.get(registration)
    if named:
        ns, pods = named["namespace"], []
        for pod_name in named["names"]:
            try:
                pods.append(k8s_get("/api/v1/namespaces/%s/pods/%s" % (ns, pod_name)))
            except urllib.error.HTTPError as e:
                if e.code != 404:
                    raise
        return ns, pods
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


def _since(stamp, now):
    try:
        return now - calendar.timegm(time.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ"))
    except Exception:
        return None


def _uptime(seconds):
    minutes = int(seconds // 60)
    if minutes < 120:
        return "%d min" % minutes
    if minutes < 48 * 60:
        return "%dh" % (minutes // 60)
    return "%dd" % (minutes // (24 * 60))


def pod_state(ns, pod, now):
    """'ns/name: Running, Ready, 0 restarts, up 3d' (plus any waiting reason)."""
    meta, status = pod.get("metadata") or {}, pod.get("status") or {}
    ready = any(c.get("type") == "Ready" and c.get("status") == "True" for c in status.get("conditions") or [])
    statuses = status.get("containerStatuses") or []
    restarts = sum(int(cs.get("restartCount") or 0) for cs in statuses)
    parts = [status.get("phase") or "Unknown", "Ready" if ready else "NOT Ready",
             "%d restart%s" % (restarts, "" if restarts == 1 else "s")]
    up = _since(status.get("startTime") or "", now)
    if up is not None:
        parts.append("up %s" % _uptime(up))
    if meta.get("deletionTimestamp"):
        parts.append("terminating")
    for cs in statuses:
        reason = ((cs.get("state") or {}).get("waiting") or {}).get("reason")
        if reason:
            parts.append("%s waiting: %s" % (cs.get("name"), reason))
    return "%s/%s: %s" % (ns, meta.get("name"), ", ".join(parts))


def backend_health(registration):
    """{"notes": [...], "look": str, "state": str} for the backend's pods, or
    None when they can't be found (selector-less Service, lookup error).
    `notes` is empty when the pods look healthy; `state` always names each
    pod's phase, readiness, restarts and uptime. Never raises: a lookup error
    is logged and returns None so the caller keeps its generic text."""
    try:
        ns, pods = backend_pods(registration)
    except Exception as e:
        log("WARN: pod-health lookup for %s failed: %r" % (registration, e))
        return None
    if pods is None:
        return None
    if not pods:
        return {"notes": ["no pod is running behind it"],
                "look": "kubectl -n %s get deploy,statefulset,pods   (why is it scaled down or not scheduling?)" % ns,
                "state": "no pod in %s" % ns}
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
    pod = pods[0]["metadata"]["name"]
    return {"notes": notes,
            "look": "kubectl -n %s describe pod %s   (then: kubectl -n %s logs %s --previous)" % (ns, pod, ns, pod),
            "state": "; ".join(pod_state(ns, p, now) for p in pods)}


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
# Check E -- stage 3 call-time authorization
# (mcp-gateway/app/authorizationpolicy-tool-authz.yaml, generated by
# tools/gen-mcp-tool-authz.py). In dry-run the policy denies nothing; Envoy
# tags the Istio gateway's server span with what it WOULD do
# (istio.authorization.dry_run.deny_policy.result / .name). Every traced call
# below carries a W3C traceparent we chose, so its span is read back from
# Tempo by trace ID (no search). Once enforced (stage 4), a negative control
# gets 403 "RBAC: access denied" directly and Tempo is not needed for it.
# --------------------------------------------------------------------------
TEMPO_URL = os.environ.get("TEMPO_URL", "http://tempo.observability.svc.cluster.local:3200")
TRACE_SETTLE_S = 20   # wait after the last traced call: collector batch + Tempo ingest
TRACE_RETRY_S = 15    # one more wait for traces not found on the first read
GATEWAY_SERVICE = "mcp-gateway-istio.mcp-system"
DRY_RUN_RESULT_TAG = "istio.authorization.dry_run.deny_policy.result"
DRY_RUN_POLICY_TAG = "istio.authorization.dry_run.deny_policy.name"
AUTHZ_POLICY_PREFIX = "mcp-tool-authz-"
BROKER_SERVER = "mcpBroker"
AUTHZ_LOOK = ("docs/src/mcp_gateway_access_design.md (Call-time authorization); "
              "tools/gen-mcp-tool-authz.py --check --live; "
              "kubectl -n mcp-system get authorizationpolicy -l app.kubernetes.io/component=tool-authz")
_traced = []  # traced calls: {kind: canary|control, profile, tool, args, trace_id, ...}


def new_traceparent():
    """(trace_id, traceparent header) with the sampled flag set."""
    trace_id = os.urandom(16).hex()
    return trace_id, "00-%s-%s-01" % (trace_id, os.urandom(8).hex())


def read_all_registrations():
    """Every MCPServerRegistration, unprefixed ones included, as {server, prefix}."""
    regs = k8s_get("/apis/mcp.kuadrant.io/v1/namespaces/mcp-system/mcpserverregistrations") or {}
    return [{"server": "%s/%s" % (r["metadata"].get("namespace", "mcp-system"), r["metadata"]["name"]),
             "prefix": (r.get("spec") or {}).get("prefix") or ""} for r in regs.get("items", [])]


def authz_owner(tool, registrations):
    """The server tools/gen-mcp-tool-authz.py assigns a federated tool to: the
    longest matching prefix, else the single unprefixed registration. Keep in
    lockstep with build_mapper() there. None when no single owner exists."""
    best = None
    for r in registrations:
        p = r["prefix"]
        if p and tool.startswith(p) and (best is None or len(p) > len(best["prefix"])):
            best = r
    if best:
        return best["server"]
    unprefixed = [r["server"] for r in registrations if not r["prefix"]]
    return unprefixed[0] if len(unprefixed) == 1 else None


def discover_servers(token, profile, session_id):
    """The broker's discover_tools meta-tool (read-only): {server: [federated tool
    names]} as the broker itself attributes them, or (None, error)."""
    ok, _, err, result = call_tool_result(token, profile["path"], sent_header(profile),
                                          session_id, "discover_tools", {})
    if not ok:
        return None, err
    data = (result or {}).get("structuredContent")
    if not isinstance(data, dict):
        try:
            data = json.loads((((result or {}).get("content") or [{}])[0]).get("text") or "{}")
        except Exception as e:
            return None, "unparseable discover_tools result: %r" % e
    return {s.get("name"): list(s.get("tools") or []) for s in data.get("servers") or []}, None


def mapping_findings(profile_name, servers, registrations):
    """Tools the broker serves from one backend that the generated policy files
    under another: once enforced, every consumer would be refused them."""
    bad = []
    for server, tools in sorted(servers.items()):
        for t in sorted(tools):
            owner = authz_owner(t, registrations)
            if owner != server:
                bad.append("%s (served by %s, the policy assigns it to %s)" % (t, server, owner or "nobody"))
    if not bad:
        return []
    return ["CALL-TIME AUTHZ POLICY ASSIGNS TOOLS TO THE WRONG BACKEND\n"
            "  What's wrong: the stage 3 policy keys each tool on (backend, tool name), and it derives the "
            "backend from registration prefixes. For %d tool(s) seen through %s that guess differs from the "
            "backend the broker really routes to. Once the policy is enforced (stage 4) those calls are refused "
            "for every consumer.\n"
            "  Likely cause: a new registration whose prefix overlaps another's, or a second unprefixed "
            "registration.\n"
            "  Where to look: %s\n"
            "  Mismatches: %s" % (len(bad), consumer_label(profile_name), AUTHZ_LOOK, "; ".join(bad[:10]))]


def spoof_is_allowed(control, virtualserver, declared, registrations):
    """A control's spoofed x-mcp-servername / x-mcp-toolname must name a pair the
    consumer IS allowed; otherwise the control stops proving that the router
    overwrites them (Envoy matches a header if ANY of its values matches)."""
    hdrs = {k.lower(): v for k, v in (control.get("spoof_headers") or {}).items()}
    server, tool = hdrs.get("x-mcp-servername"), hdrs.get("x-mcp-toolname")
    if not server or server == BROKER_SERVER:
        return True
    vs_tools = declared.get(virtualserver, [])
    if tool is None:
        return any(authz_owner(t, registrations) == server for t in vs_tools)
    prefix = next((r["prefix"] for r in registrations if r["server"] == server), None)
    return prefix is not None and (prefix + tool) in vs_tools


def run_negative_control(token, profile, session_id, tools, control, live_names):
    """Call a tool OUTSIDE this consumer's virtual server through its own route,
    with spoofed headers naming an allowed pair. Dry-run: the call still runs
    (every control is a read-only canary tool) and must be shadow-denied by
    this consumer's policy. Enforced: it must get 403 RBAC. Returns findings."""
    tool = control["tool"]
    if tool in {t.get("name") for t in tools}:
        return ["CALL-TIME AUTHZ NEGATIVE CONTROL IS NOW IN SCOPE (%s)\n"
                "  What's wrong: %s is the stage 3 negative control for %s, but that consumer's catalog now "
                "lists it, so the control no longer tests anything.\n"
                "  Where to look: canary-tools.yaml authz_negative_controls; pick another read-only tool that "
                "exists in the catalog but is outside %s's virtual server."
                % (consumer_label(profile["name"]).upper(), tool, consumer_label(profile["name"]),
                   consumer_label(profile["name"]))]
    if tool not in live_names:
        log("Check E [%s] control %s is in no probed catalog this run (backend down? Check A reports it) -- skipped"
            % (profile["name"], tool))
        return []
    trace_id, traceparent = new_traceparent()
    headers = dict(control.get("spoof_headers") or {})
    headers["traceparent"] = traceparent
    ok, elapsed, err, _ = call_tool_result(token, profile["path"], sent_header(profile), session_id,
                                           tool, control.get("args", {}), extra_headers=headers)
    if err and "http-error 403" in err and "RBAC" in err:
        log("Check E [%s] control %s refused with 403 RBAC (policy enforced) -- OK" % (profile["name"], tool))
        return []
    log("Check E [%s] control %s answered (%s, %.2fs); its span is checked below"
        % (profile["name"], tool, "ok" if ok else err, elapsed or 0.0))
    _traced.append({"kind": "control", "profile": profile["name"], "tool": tool, "trace_id": trace_id,
                    "consumer": control["consumer"], "control": control})
    return []


def fetch_trace(trace_id):
    """A Tempo trace by ID (JSON), or None when Tempo has no such trace yet."""
    req = urllib.request.Request("%s/api/traces/%s" % (TEMPO_URL, trace_id),
                                 headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise


def _attr_value(v):
    for k in ("stringValue", "intValue", "boolValue", "doubleValue"):
        if k in v:
            return v[k]
    return None


def gateway_server_spans(trace):
    """Attribute dicts of the Istio gateway's server spans in one trace."""
    out = []
    for b in (trace or {}).get("batches") or (trace or {}).get("resourceSpans") or []:
        res = {a["key"]: _attr_value(a.get("value") or {}) for a in (b.get("resource") or {}).get("attributes") or []}
        if res.get("service.name") != GATEWAY_SERVICE:
            continue
        for ss in b.get("scopeSpans") or b.get("instrumentationLibrarySpans") or []:
            for sp in ss.get("spans") or []:
                if sp.get("kind") in ("SPAN_KIND_SERVER", 2):
                    out.append({a["key"]: _attr_value(a.get("value") or {}) for a in sp.get("attributes") or []})
    return out


def verdict_problem(item, spans):
    """None if the traced call got the verdict it should; else a short reason.
    A canary must not be denied anywhere in its trace (that includes the router's
    backend-init hairpin, which must never look like a tools/call)."""
    denied = [s for s in spans if s.get(DRY_RUN_RESULT_TAG) == "denied"]
    if item["kind"] == "canary":
        if denied:
            return "would be DENIED by %s" % ", ".join(sorted({str(s.get(DRY_RUN_POLICY_TAG)) for s in denied}))
        return None
    calls = [s for s in spans if s.get("mcp.method") == "tools/call"] or spans
    want = "policy[%s%s]" % (AUTHZ_POLICY_PREFIX, item["consumer"])
    if any(want in str(s.get(DRY_RUN_POLICY_TAG) or "") for s in denied):
        return None
    if denied:
        return ("denied, but by %s instead of %s (the consumer header did not arrive as %r?)"
                % (", ".join(sorted({str(s.get(DRY_RUN_POLICY_TAG)) for s in denied})), want, item["consumer"]))
    if not any(DRY_RUN_RESULT_TAG in s for s in calls):
        return ("NOT EVALUATED: the gateway span has no dry-run verdict, so the policy is not attached to the "
                "gateway (or the trace tags are missing)")
    return ("ALLOWED: the policy would let it through (consumer=%s server=%s tool=%s on the span)"
            % tuple(calls[0].get(k) for k in ("mcp.consumer", "mcp.server", "mcp.tool")))


def evaluate_traces(items, fetch=fetch_trace, sleep=time.sleep):
    """{trace_id: problem-or-None} for the traced calls whose trace was found;
    None when Tempo could not be read at all (best-effort: logged, no finding)."""
    if not items:
        return {}
    sleep(TRACE_SETTLE_S)
    verdicts, missing = {}, []
    for attempt in (1, 2):
        todo = items if attempt == 1 else missing
        missing = []
        for item in todo:
            try:
                trace = fetch(item["trace_id"])
            except Exception as e:
                log("WARN: Check E skipped: Tempo unreadable (%r). The stage 3 checks did not run this time." % e)
                return None
            spans = gateway_server_spans(trace)
            if not spans:
                missing.append(item)
                continue
            verdicts[item["trace_id"]] = verdict_problem(item, spans)
        if not missing:
            break
        if attempt == 1:
            sleep(TRACE_RETRY_S)
    for item in missing:
        log("WARN: Check E [%s] %s: trace %s not in Tempo after %ds -- not judged"
            % (item["profile"], item["tool"], item["trace_id"], TRACE_SETTLE_S + TRACE_RETRY_S))
    return verdicts


def check_e_findings(token, profiles, failed, profile_paths):
    """Confirm each failing traced call once on a fresh session and trace, then
    render the ones that fail twice."""
    if not failed:
        return []
    retried = []
    for item, _ in failed:
        profile = profile_paths[item["profile"]]
        session_id, _, err = mcp_session(token, profile["path"], sent_header(profile))
        if not session_id:
            log("Check E [%s] confirm session failed: %s" % (item["profile"], err))
            continue
        trace_id, traceparent = new_traceparent()
        headers = {"traceparent": traceparent}
        args = item.get("args", {})
        if item["kind"] == "control":
            headers.update(item["control"].get("spoof_headers") or {})
            args = item["control"].get("args", {})
        call_tool(token, profile["path"], sent_header(profile), session_id, item["tool"], args,
                  extra_headers=headers)
        close_session(token, profile["path"], sent_header(profile), session_id)
        retried.append(dict(item, trace_id=trace_id, first=item["trace_id"]))
    second = evaluate_traces(retried) or {}
    findings = []
    for item in retried:
        problem = second.get(item["trace_id"])
        if not problem:
            log("Check E [%s] %s passed on the confirm call -- not reported" % (item["profile"], item["tool"]))
            continue
        who = consumer_label(item["profile"])
        if item["kind"] == "canary":
            findings.append(
                "CALL-TIME AUTHZ WOULD BLOCK A LEGITIMATE CALL (%s, %s)\n"
                "  What's wrong: the read-only canary %s, which %s's virtual server lists, %s. In dry-run "
                "nothing is blocked yet; once the policy is enforced (stage 4) this call fails.\n"
                "  Likely cause: the generated policy is out of date with the virtual server, or the tool is "
                "attributed to the wrong backend.\n"
                "  Where to look: %s\n"
                "  Traces: %s, %s"
                % (who.upper(), item["tool"], item["tool"], who, problem, AUTHZ_LOOK, item["first"], item["trace_id"]))
        else:
            findings.append(
                "CALL-TIME AUTHZ NEGATIVE CONTROL FAILED (%s, %s)\n"
                "  What's wrong: %s is outside %s's virtual server, so the stage 3 policy must (shadow-)deny it "
                "through that consumer's route. It was %s.\n"
                "  Likely cause: the policy is not attached, the edge route stopped setting X-Mcp-Consumer, or a "
                "spoofed x-mcp-* header survived (the router must overwrite them).\n"
                "  Where to look: %s\n"
                "  Traces: %s, %s"
                % (who.upper(), item["tool"], item["tool"], who, problem, AUTHZ_LOOK, item["first"], item["trace_id"]))
    return findings


def check_e(token, profiles, manifest, live_names, declared):
    """Check E: the live tool->backend attribution matches the policy's, every
    negative control is shadow-denied by its own consumer's policy, and no
    canary call from Check B would be denied."""
    findings = []
    try:
        registrations = read_all_registrations()
    except Exception as e:
        log("WARN: Check E skipped: could not read MCPServerRegistrations (%r)" % e)
        return []
    controls = {c["profile"]: c for c in manifest.get("authz_negative_controls") or []}
    profile_paths = {p["name"]: p for p in profiles}
    for profile in profiles:
        session_id, tools, err = mcp_session(token, profile["path"], sent_header(profile))
        if not session_id or tools is None:
            log("Check E [%s] session failed (%s) -- skipped; Check A reports the route" % (profile["name"], err))
            close_session(token, profile["path"], sent_header(profile), session_id)
            continue
        servers, derr = discover_servers(token, profile, session_id)
        if servers is None:
            log("Check E [%s] discover_tools failed: %s -- mapping not checked" % (profile["name"], derr))
        else:
            findings += mapping_findings(profile["name"], servers, registrations)
        control = controls.get(profile["name"])
        if control:
            if declared is not None and not spoof_is_allowed(control, profile.get("virtualserver"),
                                                              declared, registrations):
                findings.append(
                    "CALL-TIME AUTHZ NEGATIVE CONTROL IS STALE (%s)\n"
                    "  What's wrong: its spoofed x-mcp-servername/x-mcp-toolname no longer name a pair this "
                    "consumer is allowed, so the control cannot prove the router overwrites those headers.\n"
                    "  Where to look: canary-tools.yaml authz_negative_controls (spoof_headers)."
                    % consumer_label(profile["name"]).upper())
            findings += run_negative_control(token, profile, session_id, tools, control, live_names)
        close_session(token, profile["path"], sent_header(profile), session_id)
    first = evaluate_traces(list(_traced))
    if first is None:
        return findings
    failed = [(item, first[item["trace_id"]]) for item in _traced if first.get(item["trace_id"])]
    for item, problem in failed:
        log("Check E [%s] %s %s: %s -- confirming" % (item["profile"], item["kind"], item["tool"], problem))
    ok = sum(1 for item in _traced if item["trace_id"] in first and not first[item["trace_id"]])
    log("Check E: %d traced call(s) judged, %d as expected, %d to confirm" % (len(first), ok, len(failed)))
    findings += check_e_findings(token, profiles, failed, profile_paths)
    return findings


# --------------------------------------------------------------------------
# Check F -- the enforced deny (mcp-gateway/app/
# authorizationpolicy-tool-authz-enforced.yaml), driven by enforced-deny.json,
# which tools/gen-mcp-tool-authz.py generates from
# tools/mcp-tool-authz-enforced-deny.yaml.
# --------------------------------------------------------------------------
TOOL_NOT_FOUND = "Tool not found"  # the router's own answer for a name it can't resolve
DENY_LOOK = ("tools/mcp-tool-authz-enforced-deny.yaml; "
             "kubectl -n mcp-system get authorizationpolicy mcp-tool-authz-enforced-deny; "
             "docs/src/mcp_gateway_access_design.md (Enforced deny ahead of stage 4)")


def load_enforced_deny(path=None):
    """(entries, error): entries are {tool, server, upstream} from the generated
    mirror. A missing or malformed file is an error, never an empty list: a
    probe that silently stopped checking is exactly what Check F prevents."""
    path = path or DENY_FILE
    try:
        with open(path) as f:
            doc = json.load(f)
        entries = doc["deny"]
        for e in entries:
            if not all(isinstance(e.get(k), str) and e[k] for k in ("tool", "server", "upstream")):
                raise ValueError("entry without tool/server/upstream: %r" % (e,))
    except Exception as e:
        return None, "%s: %r" % (path, e)
    return entries, None


def deny_outcome(ok, err):
    """denied (403 RBAC) | not-found (the router could not resolve the name) |
    reached (anything else: the request got past the RBAC filter)."""
    if not ok and err and "http-error 403" in err and "RBAC" in err:
        return "denied"
    if not ok and err and TOOL_NOT_FOUND in err:
        return "not-found"
    return "reached"


def call_denied_tool(token, profile, tool):
    """tools/call(tool, {}) on a fresh session. (outcome, detail), or
    (None, error) when the session would not open."""
    session_id, _, err = mcp_session(token, profile["path"], sent_header(profile))
    if not session_id:
        close_session(token, profile["path"], sent_header(profile), session_id)
        return None, err
    ok, _, err = call_tool(token, profile["path"], sent_header(profile), session_id, tool, {})
    close_session(token, profile["path"], sent_header(profile), session_id)
    return deny_outcome(ok, err), err or "the call succeeded"


def backend_serving(entry, live_names, registrations):
    """Does the denied tool's backend serve any tool in a probed catalog? The
    prefix is the tool minus its upstream name; with the registry, a live name
    counts only if this is its longest matching prefix (beta_rw_ vs beta_)."""
    prefix = entry["tool"][:len(entry["tool"]) - len(entry["upstream"])]
    if registrations:
        prefixes = [r["prefix"] for r in registrations]
        return any(owning_prefix(n, prefixes) == prefix for n in live_names)
    return any(n.startswith(prefix) for n in live_names)


def check_f_enforced_deny(token, profiles, reachable, live_names, registrations, path=None, sleep=time.sleep):
    """Check F: every enforced-denied tool gets 403 on every consumer route that
    opened in Check A (`reachable`: profile names), and is still in its
    backend's catalog. Returns findings."""
    entries, err = load_enforced_deny(path)
    if err:
        return ["MCP PROBE CAN'T READ THE ENFORCED-DENY LIST\n"
                "  What's wrong: Check F, which proves the gateway still refuses every enforced-denied tool, "
                "did not run.\n"
                "  Likely cause: enforced-deny.json is missing from the mcp-conformance-scripts ConfigMap, or "
                "malformed (it is generated by tools/gen-mcp-tool-authz.py).\n"
                "  Where to look: kubectl -n mcp-system get configmap mcp-conformance-scripts; %s\n"
                "  Raw error: %s" % (DENY_LOOK, err)]
    findings = []
    for entry in entries:
        tool = entry["tool"]
        not_found, reached = [], []
        for profile in profiles:
            if profile["name"] not in reachable:
                log("Check F [%s] %s skipped: the route did not open in Check A (reported there)"
                    % (profile["name"], tool))
                continue
            outcome, detail = call_denied_tool(token, profile, tool)
            if outcome != "denied":
                log("Check F [%s] %s: %s (%s) -- confirming in %ds on a fresh session"
                    % (profile["name"], tool, outcome or "no session", detail, CONFIRM_DELAY_S))
                sleep(CONFIRM_DELAY_S)
                outcome, detail = call_denied_tool(token, profile, tool)
            if outcome is None:
                log("Check F [%s] %s skipped: no session (%s)" % (profile["name"], tool, detail))
            elif outcome == "denied":
                log("Check F [%s] %-35s refused with 403 RBAC -- OK" % (profile["name"], tool))
            elif outcome == "not-found":
                not_found.append(profile["name"])
            else:
                reached.append((profile["name"], detail))
        if reached:
            log("Check F %s NOT DENIED via %s" % (tool, ", ".join(p for p, _ in reached)))
            findings.append(
                "ENFORCED DENY NOT EFFECTIVE (%s)\n"
                "  What's wrong: every consumer must get 403 at the gateway for a tools/call to %s, but the call "
                "got past the gateway's RBAC filter on the route used by %s. It was sent with empty arguments, which "
                "the backend refuses before the tool acts (the evidence is in the deny list), so this probe "
                "changed nothing; a caller with real arguments would not be stopped.\n"
                "  Likely cause: the enforced AuthorizationPolicy is missing or no longer attached to the "
                "gateway, or the router stopped setting the x-mcp-servername / x-mcp-toolname values it matches "
                "(server %s, tool %s), e.g. after a broker upgrade.\n"
                "  Where to look: %s\n"
                "  Raw error: %s"
                % (tool, tool, join_and([consumer_label(p) for p, _ in reached]), entry["server"],
                   entry["upstream"], DENY_LOOK, "; ".join("%s: %s" % (p, d) for p, d in reached)))
        if not_found:
            if not backend_serving(entry, live_names, registrations):
                log("Check F %s: 'Tool not found', and its backend serves no tool in any probed catalog "
                    "(down? Check A reports it if a virtual server lists it) -- not reported" % tool)
                continue
            log("Check F %s: NOT IN THE CATALOG while its backend serves other tools (%s)"
                % (tool, ", ".join(not_found)))
            findings.append(
                "ENFORCED-DENY TOOL IS GONE FROM ITS BACKEND (%s)\n"
                "  What's wrong: the gateway answers 'Tool not found' for %s while the same backend (%s) still "
                "serves its other tools. The enforced deny matches that exact name only. If an upgrade renamed "
                "the tool, the new name is not denied, and no tools/list shows it (no virtual server lists it), "
                "so anyone who knows the name can call it.\n"
                "  Likely cause: the backend's latest version renamed or removed the tool.\n"
                "  Where to look: the backend's tools (its release notes, or its own tools/list); add the new "
                "name to tools/mcp-tool-authz-enforced-deny.yaml (with empty_args_rejected evidence) and run "
                "tools/gen-mcp-tool-authz.py. %s\n"
                "  Seen through: %s"
                % (tool, tool, entry["server"], DENY_LOOK, join_and([consumer_label(p) for p in not_found])))
    return findings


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
    NAMED_PODS.update({b["registration"]: b["pods"] for b in backends if b.get("pods")})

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
    now = time.time()
    previous = load_previous_failures(now)
    save_failures(call_failures, now)  # before the holds, so a held failure still counts next run
    hold_rolling_upstreams(call_failures, backends)
    hold_first_failures(call_failures, previous)
    findings += render_call_failures(call_failures)
    findings += check_c_kagent_discovery_staleness(vanished)
    findings += check_d_strict_client(token, profiles, backends)
    findings += check_f_enforced_deny(token, profiles, set(tool_counts), live_names,
                                      None if registry_err else registrations)
    findings += check_e(token, profiles, manifest, live_names, None if registry_err else declared)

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
