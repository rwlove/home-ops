#!/usr/bin/env python3
"""Deterministic backstops for the network-triage watcher: flow-table
exhaustion claims (CILIUM_VERIFY_FLOWS), BGP-authentication claims
(CILIUM_VERIFY_BGP), BGP received-routes claims (CILIUM_VERIFY_BGP_ROUTES),
BGP advertised-routes claims (CILIUM_VERIFY_BGP_ADVERTISED), Omada device
CPU/memory claims (OMADA_VERIFY_LOAD), Omada "0 clients" claims
(OMADA_VERIFY_CLIENTS) and "HTTPRoute has no ready endpoints" claims for
workloads scaled to zero by design (CILIUM_VERIFY_ZERO_REPLICAS), the latter
six at the bottom of this file.

Opt-in (CILIUM_VERIFY_FLOWS=true, set only on cronjob-network-triage.yaml):
before the shared triage_run.py send-gate emails a PROBLEM body, any chunk that
CLAIMS Cilium/Hubble flow-table, conntrack, or BPF-map exhaustion is checked
against Prometheus ground truth. If every signal positively confirms the maps
are healthy, that chunk -- and ONLY that chunk -- is dropped.

Why: the network-operator (local 35B) has twice paged "flow table exhaustion on
all nodes, connections dropped" (2026-11-15, 2026-11-21) off `hubble status` /
`hubble list nodes` reading "Current/Max Flows 65,535/65,535 (100%)". That
figure is the Hubble observer RING BUFFER (cilium values.yaml
`hubble.eventBufferCapacity: "65535"`) -- it reads 100% by design once it wraps
and never drops traffic. The 11-21 page also proposed raising
`bpf-map-dynamic-size-ratio` from 0.0025 "100x below the default of 0.25" --
0.0025 IS Cilium's default; the suggested change would have bloated every BPF
map 100x behind a cluster-wide agent restart. The prompt-level grounding guard
(home-ops#15951) did not hold, so per the fleet rule (model-reasoning false
positive -> fix deterministically in the harness, not by prompt-steering) the
claim is checked against the real signals here.

Ground truth (both must confirm; either failing keeps the chunk):
  1. cilium_bpf_map_pressure for CT/NAT maps returns data AND its max < 0.9
  2. cilium_drop_count_total for map-insertion-failure reasons over the window
     is 0 (an empty vector counts as 0 -- only once (1) has proven Prometheus
     answers and the Cilium metrics exist)

hubble_lost_events_total is deliberately NOT a signal. Every source of it
(hubble_ring_buffer, observer_events_queue, perf_event_ring_buffer) counts
flow EVENTS the observability pipeline failed to record, never a datapath
drop, so it cannot prove or disprove map exhaustion. It only ever kept false
pages alive: 3 ring-buffer events on 2026-11-28, and on 2026-12-06 one
08:30-09:00 ET burst (~243k observer-queue + 860 perf-ring events, zero
since) held the gate "not confirmed" for the next 6h while CT/NAT pressure
sat at 9% with zero insertion drops.

FAIL-SAFE DIRECTION: this module can only ever REMOVE a chunk it has POSITIVELY
verified as a false claim. PROM_URL unset, Prometheus unreachable, an empty or
unparseable result, or real pressure/drops -> the body is returned UNCHANGED.
A verify failure must never bury a real finding.

Stdlib only -- no deps, matches the rest of this app.
"""
import json
import os
import re
import urllib.parse
import urllib.request

import longhorn_verify  # reuse its markdown chunk splitter (same discipline)

PRESSURE_MAX = 0.9
# A RECHECK item is judged before the re-check wait on an instant pressure
# reading, so it is dropped only with headroom a map cannot close in 15 min.
PRESSURE_MAX_RECHECK = 0.5
WINDOW = "6h"  # matches the network-triage cadence

# A chunk is a flow-exhaustion CLAIM only when it names a flow/conntrack/BPF-map
# subject AND an exhaustion verb/figure. Both halves required so an unrelated
# finding that merely mentions Hubble (e.g. a policy-drop verdict) is untouched.
_SUBJECT = re.compile(
    r"(?i)(flow[ \t-]*(table|map|buffer|capacity)|\bflows?\b.{0,40}\bhubble\b|"
    r"\bhubble\b.{0,60}\bflows?\b|conntrack|\bct[ \t_-]*(map|table)|"
    r"bpf[ \t_-]*map|bpf-map-dynamic-size-ratio|flow-table-size|"
    r"65,?535[ \t]*/[ \t]*65,?535)"
)
_EXHAUST = re.compile(
    r"(?i)(exhaust|saturat|\bfull\b|100[ \t]*%|at capacity|overflow|"
    r"being dropped|connections? (are |is )?(being )?dropped|dropping)"
)

Q_PRESSURE = 'max(cilium_bpf_map_pressure{map_name=~"(ct|nat|snat).*"})'
Q_INSERT_DROPS = (
    'sum(increase(cilium_drop_count_total{reason=~"(?i).*(insertion failed|'
    'map full|no space).*"}[%s]))' % WINDOW
)


# A remediation chunk ("Proposed fix: ...") that directly follows a dropped
# claim belongs to it; left behind it still emails a config change for a
# problem that doesn't exist (2026-11-28 replay).
_FIX_LEAD = re.compile(
    r"(?i)^[\s*_>#-]*(proposed fix|fix|next step|recommended (fix|action)|"
    r"remediation|rollback)\b"
)


def _plain(chunk):
    """Strip markdown code-span and emphasis marks before matching. The model
    writes "`received: 0` routes" as often as "received 0 routes"; the
    backtick between "0" and "routes" defeated _ROUTES_CLAIM on 2026-12-09
    19:04 ET and a false master3/worker6 claim was mailed."""
    return re.sub(r"[`*]", "", chunk)


# Subjects that only ever appear in the ring-buffer misread. The model has
# learned to phrase it as a question with no exhaustion word ("confirm if this
# governs the 65,535 per-node cap", 2026-12-11 07:05 ET), so these count as a
# claim on their own. A real exhaustion still survives the Prometheus gate.
_CAP_SUBJECT = re.compile(
    r"(?i)bpf-map-dynamic-size-ratio|flow-table-size|\b65,535\b"
)


# A RECHECK: item is the agent's one-line "this may be a problem" note:
# 2026-12-12 07:01 ET "Cilium flow table utilization — monitor if it
# stabilizes" carried no exhaustion word and was mailed after the same run's
# PROBLEM version had been dropped. In recheck mode a CT/flow table named with
# a usage word is a claim, and Prometheus still decides. Only what
# Q_PRESSURE / Q_INSERT_DROPS measure: a GC, timeout, leak, policy/LB-map or
# relay item is not a CT-capacity claim, so the metrics cannot contradict it.
_RECHECK_FLOW_SUBJECT = re.compile(
    r"(?i)flow[ \t-]*(table|map)|conntrack[ \t_-]*(table|map)|"
    r"\bct[ \t_-]*(map|table)")
_RECHECK_FLOW_USAGE = re.compile(
    r"(?i)utiliz|usage|capacity|\bsize|sizing|\bfill|pressure|headroom|"
    r"stabiliz")
_RECHECK_FLOW_EXCLUDE = re.compile(
    r"(?i)garbage|\bgc\b|interval|time[ \t-]*out|timing[ \t]+out|latency|"
    r"leak|polic|\blb\b|lb[46]|service|\boom|relay|hubble|lost[ \t]+events|"
    r"\bdns\b|udp/53|snat|port[ \t]+alloc")


def _recheck_flow_claim(chunk):
    return bool(_RECHECK_FLOW_SUBJECT.search(chunk)
                and _RECHECK_FLOW_USAGE.search(chunk)
                and not _RECHECK_FLOW_EXCLUDE.search(chunk))


# A chunk that reports an OBSERVED pod fault ("relay pod restarted 3x",
# "OOMKilled", "crashloop") carries a finding the map metrics cannot test, so it
# is never a capacity claim, whatever else it says (warden probe 2026-12-12:
# "Hubble relay flow buffer dropping events … relay pod restarted 3x" was
# dropped). Past tense and counts only: the false genre's imperative fixes
# ("propose restarting hubble-relay") stay claims.
_OBSERVED_POD_FAULT = re.compile(
    r"(?i)\boom[ \t-]*kill\w*|\booming\b|\boom'?d\b|crash[ \t-]*loop\w*|"
    r"\bcrash(?:ed|es|ing)\b|\brestarted\b|\b\d+[ \t]+restarts?\b|"
    r"\brestarts?[ \t]*[:=][ \t]*\d+")


def is_flow_exhaustion_claim(chunk, recheck=False):
    chunk = _plain(chunk)
    if _OBSERVED_POD_FAULT.search(chunk):
        return False
    if _CAP_SUBJECT.search(chunk):
        return True
    if recheck and _recheck_flow_claim(chunk):
        return True
    return bool(_SUBJECT.search(chunk) and _EXHAUST.search(chunk))


def _drop_claims(chunks, is_claim=None):
    """Remove claim chunks plus the fix chunk immediately following each."""
    is_claim = is_claim or is_flow_exhaustion_claim
    kept, dropped, prev_dropped = [], 0, False
    for c in chunks:
        if is_claim(c) or (prev_dropped and _FIX_LEAD.match(c)):
            dropped += 1
            prev_dropped = True
            continue
        kept.append(c)
        prev_dropped = False
    return kept, dropped


def _query(prom_url, expr, timeout=10):
    """Instant query -> list of float sample values (empty list = empty vector)."""
    url = prom_url + "/api/v1/query?query=" + urllib.parse.quote(expr)
    with urllib.request.urlopen(url, timeout=timeout) as r:
        data = json.loads(r.read().decode("utf-8", "replace"))
    if data.get("status") != "success":
        raise ValueError("prometheus status=%r" % data.get("status"))
    return [float(s["value"][1]) for s in data["data"]["result"]]


def maps_confirmed_healthy(prom_url, log=None, query=None, limit=PRESSURE_MAX):
    """True only when both ground-truth signals positively confirm no
    flow/conntrack exhaustion. Any failure or ambiguity -> False."""
    q = query or (lambda expr: _query(prom_url, expr))
    try:
        pressure = q(Q_PRESSURE)
        drops = q(Q_INSERT_DROPS)
    except Exception as e:  # noqa: BLE001 -- any fetch/parse failure: don't confirm
        if log:
            log("cilium-verify: prometheus query failed (%s) -- not confirmed" % e)
        return False
    ok = (bool(pressure) and max(pressure) < limit
          and sum(drops) == 0)
    if log:
        log("cilium-verify: ct/nat map pressure max=%s insertion_drops(%s)=%s "
            "-> %s"
            % (pressure and "%.3f" % max(pressure), WINDOW, sum(drops),
               "HEALTHY" if ok else "not confirmed"))
    return ok


def suppress_false_exhaustion(body, log=None, query=None, recheck=False):
    """Drop every chunk that claims flow/conntrack/BPF-map exhaustion when
    Prometheus positively confirms the maps are healthy. Everything else is
    returned unchanged; on ANY failure the body is returned UNCHANGED.
    recheck=True: the body holds RECHECK items (_recheck_flow_claim), judged
    against PRESSURE_MAX_RECHECK."""
    try:
        prom_url = os.environ.get("PROM_URL", "").rstrip("/")
        if not prom_url and query is None:
            return body
        chunks = longhorn_verify._split_chunks(body)

        def is_claim(c):
            return is_flow_exhaustion_claim(c, recheck=recheck)

        claims = [c for c in chunks if is_claim(c)]
        if not claims:
            return body
        limit = PRESSURE_MAX_RECHECK if recheck else PRESSURE_MAX
        if not maps_confirmed_healthy(prom_url, log=log, query=query,
                                      limit=limit):
            return body
        kept, dropped = _drop_claims(chunks, is_claim)
        if log:
            log("cilium-verify: dropped %d flow-exhaustion claim/fix chunk(s) "
                "contradicted by live map pressure / insertion-drop metrics"
                % dropped)
        return "\n\n".join(kept).rstrip()
    except Exception as e:  # noqa: BLE001
        if log:
            log("cilium-verify: suppress failed (%s) -- passing body through "
                "unchanged" % e)
        return body


# --- BGP authentication claims (CILIUM_VERIFY_BGP=true) ---------------------
#
# Lovenet's eBGP sessions to the gateway are unauthenticated BY DESIGN (a
# single-homed peer on the trusted management LAN). The network-operator has
# twice paged that as a problem: 2026-11-09 it read `cilium.io/MissingAuthSecret`
# `status: "False"` + message "Auth Secret is not configured" as firing, and
# 2026-11-30 an ungrounded retry repeated it ("all 4 peers MissingAuthSecret
# True"). The shared GROUNDING contract (home-ops#15956) did not stop it.
#
# Ground truth: Prometheus `cilium_bgp_control_plane_session_state` (1 =
# established) has series AND every one stayed 1 across the window. Healthy
# sessions on a no-auth design mean an auth claim has nothing to fix: a real
# MD5 mismatch would never reach established. Any non-1 sample, an empty
# vector, or a query failure keeps the chunk. If BGP auth is ever introduced,
# delete this check: a missing secret could then coexist with a live session.
# No word boundaries: the model names the CRD or a mangled object path
# ("CiliumBGPNodeConfig/BGP_peer", 2026-12-13), where \b never fires.
_BGP = re.compile(r"(?i)bgp")
_AUTH = re.compile(
    r"(?i)missing[ \t_-]*auth[ \t_-]*secret|auth(?:entication)?[ \t_-]*secret|"
    r"\bmd5\b|\bunauthenticated\b|"
    r"auth(?:entication)?[ \t]+(?:is[ \t]+)?(?:not[ \t]+)?configured|"
    r"auth(?:entication)?[ \t]+posture|\bpassword\b|tcp[ \t-]*ao"
)
# A chunk that ALSO describes a routing/session symptom is not purely an auth
# claim -- healthy session state does not prove routes are advertised -- so it
# is never dropped here.
_BGP_SYMPTOM = re.compile(
    r"(?i)advertis|\broutes?\b|prefix|not[ \t]+established|\bidle\b|"
    r"\bflap|\bdown\b|withdraw|unreachable"
)
Q_BGP_SESSIONS = (
    "min_over_time(cilium_bgp_control_plane_session_state[%s])" % WINDOW
)


def is_bgp_auth_claim(chunk):
    chunk = _plain(chunk)
    return bool(_BGP.search(chunk) and _AUTH.search(chunk)
                and not _BGP_SYMPTOM.search(chunk))


def bgp_sessions_confirmed_healthy(prom_url, log=None, query=None):
    """True only when at least one BGP session series exists and none dropped
    below established (1) over the window."""
    q = query or (lambda expr: _query(prom_url, expr))
    try:
        states = q(Q_BGP_SESSIONS)
    except Exception as e:  # noqa: BLE001 -- any fetch/parse failure: don't confirm
        if log:
            log("cilium-verify: prometheus BGP query failed (%s) -- not confirmed" % e)
        return False
    ok = bool(states) and min(states) == 1
    if log:
        log("cilium-verify: bgp sessions=%d min_state(%s)=%s -> %s"
            % (len(states), WINDOW, states and min(states),
               "HEALTHY" if ok else "not confirmed"))
    return ok


def suppress_false_bgp_auth(body, log=None, query=None):
    """Drop every chunk claiming a BGP authentication problem, plus the fix
    chunk that follows it, when Prometheus confirms every session stayed
    established. On ANY failure the body is returned UNCHANGED."""
    try:
        prom_url = os.environ.get("PROM_URL", "").rstrip("/")
        if not prom_url and query is None:
            return body
        chunks = longhorn_verify._split_chunks(body)
        if not any(is_bgp_auth_claim(c) for c in chunks):
            return body
        if not bgp_sessions_confirmed_healthy(prom_url, log=log, query=query):
            return body
        kept, dropped = _drop_claims(chunks, is_bgp_auth_claim)
        if log:
            log("cilium-verify: dropped %d BGP-auth claim/fix chunk(s) -- "
                "unauthenticated by design, every session established" % dropped)
        return "\n\n".join(kept).rstrip()
    except Exception as e:  # noqa: BLE001
        if log:
            log("cilium-verify: BGP suppress failed (%s) -- passing body through "
                "unchanged" % e)
        return body


# --- BGP received-routes claims (CILIUM_VERIFY_BGP_ROUTES=true) -------------
#
# 2026-12-09 07:02 ET the network-operator mailed "worker7 BGP peer established
# but received 0 routes (all other 10 nodes receive 13 routes)". Prometheus
# `cilium_bgp_control_plane_received_routes{node="worker7..."}` read 14 for the
# whole session, as it did on all 11 nodes; the model misread one live
# `cilium bgp routes` sample taken right after the node rename.
#
# Ground truth: min_over_time(received_routes[WINDOW]) per node. The chunk is
# dropped only when it has series for EVERY node it names (all nodes, if it
# names none) AND each such series stayed > 0 for the whole window AND at least
# half of the fleet-wide best per-node minimum (so "only 1 route" on a node
# whose peers see 14 is still kept). A name Prometheus has no series for, an
# empty vector, or a query failure keeps the chunk. A chunk that also reports a
# session fault (not established, idle, down, flap, ...) is never dropped:
# that is the session-state signal's job, not this one's.
#
# 2026-12-13 07:03 ET the same misread came back as a RECHECK item with no
# receive verb: "worker7/<domain>/CiliumBGPNodeConfig/BGP_peer — established
# but 0 routes; re-check in 4h to see if routes populate". "Session up/
# established ... 0 routes" is the received-count claim by construction
# (advertised routes are never phrased against the session state).
#
# 2026-12-18 19:02 ET it came back with no "routes" word at all: "re-read the
# CiliumBGPNodeConfig for worker7 ... to see if the received count recovers to
# 11 or remains 0". The CRD's routeCount is written on peer events only, so it
# held the pre-UPDATE 0 while Prometheus read 12 on every node. "Received
# (route) count ... 0" is the same received-count claim.
_ROUTES_CLAIM = re.compile(
    r"(?i)(?:\b(?:receiv\w*|learn\w*)\b[^.\n]{0,40}?"
    r"(?:\b(?:0|zero|no|few|only[ \t]+\d+)[ \t]+routes?\b|\bno[ \t]+routes?\b)|"
    r"\b(?:0|zero|no)[ \t]+routes?[ \t]+(?:are[ \t]+|is[ \t]+|were[ \t]+|was[ \t]+)?"
    r"(?:received|learned|being[ \t]+received)|"
    r"\b(?:established|up)\b[ \t,]+(?:but|with|and)?[ \t]*"
    r"(?:only[ \t]+)?(?:0|zero|no)[ \t]+routes?\b(?![ \t]+(?:advertis|export|announc))|"
    r"\breceiv\w*[ \t]+(?:routes?[ \t]+)?count\b[^.\n]{0,60}?\b(?:0|zero)\b)"
)
_ROUTES_SESSION_FAULT = re.compile(
    r"(?i)not[ \t]+established|\bidle\b|\bflap|\bdown\b|\bactive\b[ \t]+state|"
    r"\bconnect(?:ing)?\b[ \t]+state|unreachable|session[ \t]+(?:is[ \t]+)?"
    r"(?:lost|reset|closed|dropped)|never[ \t]+established"
)
_NODE_TOKEN = re.compile(r"(?i)(?<![\w-])((?:worker|master)\d+)(?![\w-])")
Q_BGP_ROUTES = (
    "min_over_time(cilium_bgp_control_plane_received_routes[%s])" % WINDOW
)


# Recheck mode (see _RECHECK_FLOW_SUBJECT): "worker7 BGP received routes —
# check if routes start populating" (2026-12-12 07:01 ET) names the subject
# with a population word but no count. The metric is a per-node route COUNT,
# so it can only contradict a count claim: a stale, wrong, missing-prefix,
# next-hop, install or "dropped from 14 to 13" item is never matched, and
# advertised routes are not received routes.
_RECHECK_ROUTES_SUBJECT = re.compile(
    r"(?i)\b(?:receiv\w*|learn\w*)\b[^.\n]{0,20}?\broutes?\b|"
    r"\broutes?\b[^.\n]{0,20}?\b(?:receiv\w*|learn\w*)\b|"
    r"\b(?:receiv\w*|learn\w*)[ \t]+(?:routes?[ \t]+)?count\b")
_RECHECK_ROUTES_COUNT = re.compile(
    r"(?i)populat|\bcount\b|number[ \t]+of|how[ \t]+many|\bempty\b|"
    r"\b(?:0|zero|no|few)\b|start\w*[ \t]+(?:receiv|learn|arriv|com)")
_RECHECK_ROUTES_EXCLUDE = re.compile(
    r"(?i)stale|next[ \t-]*hop|install|kernel|prefix|cidr|missing|wrong|"
    r"different|default[ \t]+route|withdraw|advertis|dropp|decreas|\bfell\b|"
    r"fewer|lower|\d+\.\d+")


def _recheck_routes_claim(chunk):
    return bool(_RECHECK_ROUTES_SUBJECT.search(chunk)
                and _RECHECK_ROUTES_COUNT.search(chunk)
                and not _RECHECK_ROUTES_EXCLUDE.search(chunk))


def is_bgp_routes_claim(chunk, recheck=False):
    chunk = _plain(chunk)
    claim = _ROUTES_CLAIM.search(chunk) or (
        recheck and _recheck_routes_claim(chunk))
    return bool(_BGP.search(chunk) and claim
                and not _ROUTES_SESSION_FAULT.search(chunk))


def _routes_by_node(series):
    """{short node name: min over its series' window minimums}."""
    nodes = {}
    for labels, v in series:
        node = labels.get("node")
        if not node:
            continue
        short = node.split(".")[0].lower()
        nodes[short] = min(v, nodes.get(short, v))
    return nodes


def _routes_confirmed_flowing(chunk, nodes, strict=False):
    """True when every node the chunk names (all nodes if none) has data and
    stayed healthy for the window. strict (recheck mode): every such node held
    the fleet's best count for the whole window, not just half of it."""
    if not nodes:
        return False
    best = max(nodes.values())
    named = [n for n in nodes if re.search(
        r"(?i)(?<![\w-])%s(?![\w-])" % re.escape(n), chunk)]
    if any(t.lower() not in nodes for t in _NODE_TOKEN.findall(chunk)):
        return False  # names a node Prometheus has no series for
    targets = named or list(nodes)
    floor = best if strict else best / 2.0
    return all(nodes[n] > 0 and nodes[n] >= floor for n in targets)


def suppress_false_bgp_routes(body, log=None, query=None, recheck=False):
    """Drop every chunk claiming a BGP peer receives 0/few routes, plus the fix
    chunk that follows it, when Prometheus shows every node it names received
    routes for the whole window. On ANY failure the body is returned
    UNCHANGED. recheck=True: the body holds RECHECK items
    (_recheck_routes_claim), and every named node must hold the fleet best."""
    try:
        prom_url = os.environ.get("PROM_URL", "").rstrip("/")
        if not prom_url and query is None:
            return body
        chunks = longhorn_verify._split_chunks(body)
        if not any(is_bgp_routes_claim(c, recheck) for c in chunks):
            return body
        q = query or (lambda expr: _query_series(prom_url, expr))
        try:
            nodes = _routes_by_node(q(Q_BGP_ROUTES))
        except Exception as e:  # noqa: BLE001 -- any fetch/parse failure: don't confirm
            if log:
                log("cilium-verify: prometheus BGP routes query failed (%s) "
                    "-- not confirmed" % e)
            return body

        def is_false(c):
            return (is_bgp_routes_claim(c, recheck)
                    and _routes_confirmed_flowing(c, nodes, strict=recheck))

        kept, dropped = _drop_claims(chunks, is_false)
        if log:
            log("cilium-verify: bgp received_routes nodes=%d min_over_nodes"
                "(%s)=%s -> dropped %d claim/fix chunk(s)"
                % (len(nodes), WINDOW, nodes and min(nodes.values()), dropped))
        if not dropped:
            return body
        return "\n\n".join(kept).rstrip()
    except Exception as e:  # noqa: BLE001
        if log:
            log("cilium-verify: BGP routes suppress failed (%s) -- passing "
                "body through unchanged" % e)
        return body


# --- BGP advertised-routes claims (CILIUM_VERIFY_BGP_ADVERTISED=true) -------
#
# 2026-12-20 01:02 ET the network-operator mailed "BGP advertised_routes:
# master2/worker4 advertise 10 routes, most nodes at 8 -- verify if this
# reflects intentional extra prefixes ... and document baseline". Nothing was
# wrong. l3-bgp-advertisement announces every LoadBalancer IP, and Cilium
# announces a Service's IP from EVERY node when externalTrafficPolicy is
# Cluster, but only from nodes hosting a READY endpoint when it is Local. So
# per-node counts differ by design and move whenever a Local service's pods
# reschedule: that day 8 Cluster IPs on every node, +2 on the two ingress-
# gateway nodes (two Local gateways), +1 on each DNS node and on the SMTP
# relay node.
#
# Ground truth: the expected count per node, computed from the live Service
# and EndpointSlice objects (scoped read-only SA, see ../rbac.yaml):
#   expected(node) = IPv4 LB IPs of Cluster-policy services
#                  + IPv4 LB IPs of Local-policy services with a ready
#                    endpoint on that node
# The chunk is dropped only when EVERY ipv4 advertised_routes series in
# Prometheus equals its node's expected count, and every node the chunk names
# has a series. A node that announces one route too few (a Cluster VIP lost)
# or too many (a stale route) breaks the equality and the chunk is kept, as it
# is on any API/Prometheus failure, an empty vector, or no mounted SA token.
# A chunk naming a specific IP, a missing/withdrawn route or a session fault
# is a different claim and is never matched: a matching count does not prove
# which prefixes were announced.
_ADV_SUBJECT = re.compile(r"(?i)advertis\w*|announc\w*")
_ADV_ROUTES = re.compile(r"(?i)(?:\b|_)routes?\b|prefix\w*|\bcount")
_ADV_VARIANCE = re.compile(
    r"(?i)\bmore\b|\bfewer\b|\bmost\b|\bother[ \t]+nodes?\b|baseline|"
    r"differ\w*|inconsisten\w*|asymmetr\w*|mismatch\w*|\bextra\b|uneven|"
    r"imbalanc\w*|\bvar(?:y|ies|iance|iation)\b|\bhigher\b|\blower\b|"
    r"\bthan\b|\bvs\.?\b|\bversus\b")
_ADV_EXCLUDE = re.compile(
    r"(?i)\b\d{1,3}(?:\.\d{1,3}){3}\b|missing|not[ \t]+(?:being[ \t]+)?"
    r"(?:advertis|announc)|withdr[ae]w\w*|no[ \t]+longer|"
    r"\b(?:0|zero|no)[ \t]+routes?\b")
Q_BGP_ADVERTISED = (
    'cilium_bgp_control_plane_advertised_routes{afi="ipv4",safi="unicast"}')


def is_bgp_advertised_claim(chunk):
    chunk = _plain(chunk)
    return bool(_ADV_SUBJECT.search(chunk) and _ADV_ROUTES.search(chunk)
                and _ADV_VARIANCE.search(chunk)
                and not _ADV_EXCLUDE.search(chunk)
                and not _ROUTES_SESSION_FAULT.search(chunk))


def _ipv4_lb_ips(svc):
    return [i["ip"] for i in
            ((svc.get("status") or {}).get("loadBalancer") or {})
            .get("ingress") or [] if i.get("ip") and ":" not in i["ip"]]


def expected_advertised(services, slices):
    """{short node name: expected ipv4 LB routes} from Service and
    EndpointSlice list items, plus the Cluster-policy baseline every node
    gets (returned as key None)."""
    ready = {}  # (namespace, service) -> set of short node names
    for es in slices:
        meta = es.get("metadata") or {}
        svc = (meta.get("labels") or {}).get("kubernetes.io/service-name")
        if not svc:
            continue
        for ep in es.get("endpoints") or []:
            # An unset `ready` means ready (discovery.k8s.io/v1 API docs).
            if (ep.get("conditions") or {}).get("ready") is False:
                continue
            node = ep.get("nodeName")
            if node:
                ready.setdefault((meta.get("namespace"), svc), set()).add(
                    node.split(".")[0].lower())
    baseline, local = 0, {}
    for svc in services:
        spec = svc.get("spec") or {}
        if spec.get("type") != "LoadBalancer":
            continue
        ips = len(_ipv4_lb_ips(svc))
        if not ips:
            continue
        if spec.get("externalTrafficPolicy") == "Local":
            meta = svc.get("metadata") or {}
            for node in ready.get((meta.get("namespace"), meta.get("name")),
                                  ()):
                local[node] = local.get(node, 0) + ips
        else:
            baseline += ips
    local[None] = baseline
    return local


def _k8s_items(path):
    return longhorn_verify._get(path).get("items") or []


def _advertised_matches_expected(chunk, series, expected):
    if not series:
        return False
    baseline = expected.get(None, 0)
    nodes = set()
    for labels, v in series:
        node = (labels.get("node") or "").split(".")[0].lower()
        if not node:
            return False
        nodes.add(node)
        if v != baseline + expected.get(node, 0):
            return False
    return all(t.lower() in nodes for t in _NODE_TOKEN.findall(chunk))


def suppress_false_bgp_advertised(body, log=None, query=None, k8s=None):
    """Drop every chunk claiming per-node BGP advertised-route counts differ,
    plus the fix chunk that follows it, when every node's count equals what
    its Cluster- and Local-policy LoadBalancer services predict. On ANY
    failure the body is returned UNCHANGED."""
    try:
        prom_url = os.environ.get("PROM_URL", "").rstrip("/")
        if not prom_url and query is None:
            return body
        chunks = longhorn_verify._split_chunks(body)
        if not any(is_bgp_advertised_claim(c) for c in chunks):
            return body
        q = query or (lambda expr: _query_series(prom_url, expr))
        get = k8s or _k8s_items
        try:
            series = q(Q_BGP_ADVERTISED)
            expected = expected_advertised(
                get("/api/v1/services"),
                get("/apis/discovery.k8s.io/v1/endpointslices"))
        except Exception as e:  # noqa: BLE001 -- any fetch/parse failure: don't confirm
            if log:
                log("cilium-verify: BGP advertised ground-truth read failed "
                    "(%s) -- not confirmed" % e)
            return body

        def is_false(c):
            return (is_bgp_advertised_claim(c)
                    and _advertised_matches_expected(_plain(c), series,
                                                     expected))

        kept, dropped = _drop_claims(chunks, is_false)
        if log:
            log("cilium-verify: bgp advertised_routes series=%d baseline=%d "
                "-> dropped %d claim/fix chunk(s)"
                % (len(series), expected.get(None, 0), dropped))
        if not dropped:
            return body
        return "\n\n".join(kept).rstrip()
    except Exception as e:  # noqa: BLE001
        if log:
            log("cilium-verify: BGP advertised suppress failed (%s) -- "
                "passing body through unchanged" % e)
        return body


# --- Omada device CPU/memory claims (OMADA_VERIFY_LOAD=true) ----------------
#
# Omada switch/AP management CPUs burst to 80-90% for a few minutes many times
# a day and settle back (7d to 2026-12-06: the two 24-port switches spent ~10%
# of the week above 80%, an 8-port one 2.7%; zero port errors, flaps or
# alerts). The network-operator reads ONE live Omada sample, so it pages
# whenever its run lands on a burst: 2026-12-06 06:46 ET "<switch> CPU spike
# ... 89%" while that switch's 30m average was 2.5%.
#
# Ground truth: the omada-exporter series (5m scrape) for EVERY device the chunk
# names, by `device_name` or `device_ip`, has >= LOAD_MIN_SAMPLES samples in the
# window AND a window-average CPU and memory below LOAD_MAX_PCT. A sustained
# overload still pages. A chunk naming no known device, a device without enough
# samples, or a query failure keeps the chunk.
LOAD_WINDOW = "30m"
LOAD_MAX_PCT = 80.0
LOAD_MIN_SAMPLES = 3

_LOAD_SUBJECT = re.compile(r"(?i)\bcpu\b|\bmem(?:ory)?\b")
_LOAD_HIGH = re.compile(
    r"(?i)\d{2,3}(?:\.\d+)?[ \t]*%|spik|\bhigh\b|exceed|saturat|pegged|"
    r"overload|elevated"
)
# A chunk that ALSO reports an observed fault is not purely a load claim -- a
# calm 30m average does not disprove packet loss or a port fault -- so it is
# never dropped here. A storm or loop counts only when reported as DETECTED:
# the agent's stock speculation ("may indicate a broadcast storm", "check for
# loops") is not a symptom, and matching it let the 2026-12-06 12:45 ET page
# through.
_LOAD_SYMPTOM = re.compile(
    r"(?i)unreachable|packet[ \t-]*loss|\boffline\b|disconnect|\bflap|"
    r"\bdown\b|(?:loop|storm)[ \t]+(?:was[ \t]+)?detected|"
    r"\b(?:crc|port)[ \t]+errors?|discards"
)
Q_LOAD_CPU = "avg_over_time(omada_device_cpu_percentage[%s])" % LOAD_WINDOW
Q_LOAD_MEM = "avg_over_time(omada_device_mem_percentage[%s])" % LOAD_WINDOW
Q_LOAD_SAMPLES = (
    "count_over_time(omada_device_cpu_percentage[%s])" % LOAD_WINDOW
)


def is_device_load_claim(chunk):
    chunk = _plain(chunk)
    return bool(_LOAD_SUBJECT.search(chunk) and _LOAD_HIGH.search(chunk)
                and not _LOAD_SYMPTOM.search(chunk))


def _query_series(prom_url, expr, timeout=10):
    """Instant query -> list of (labels, float) pairs."""
    url = prom_url + "/api/v1/query?query=" + urllib.parse.quote(expr)
    with urllib.request.urlopen(url, timeout=timeout) as r:
        data = json.loads(r.read().decode("utf-8", "replace"))
    if data.get("status") != "success":
        raise ValueError("prometheus status=%r" % data.get("status"))
    return [(s["metric"], float(s["value"][1]))
            for s in data["data"]["result"]]


def _device_load(q):
    """{device_name: {"ip", "cpu", "mem", "n"}} from the omada-exporter."""
    devs = {}
    for key, expr in (("cpu", Q_LOAD_CPU), ("mem", Q_LOAD_MEM),
                      ("n", Q_LOAD_SAMPLES)):
        for labels, v in q(expr):
            name = labels.get("device_name")
            if not name:
                continue
            d = devs.setdefault(name, {"ip": labels.get("device_ip", "")})
            d[key] = max(v, d.get(key, v))
    return devs


def _names_device(chunk, name, ip):
    if re.search(r"(?i)(?<![\w-])%s(?![\w-])" % re.escape(name), chunk):
        return True
    return bool(ip) and bool(
        re.search(r"(?<![\d.])%s(?!\.?\d)" % re.escape(ip), chunk))


def _load_confirmed_calm(chunk, devs):
    named = [(n, d) for n, d in devs.items()
             if _names_device(chunk, n, d.get("ip", ""))]
    return bool(named) and all(
        d.get("n", 0) >= LOAD_MIN_SAMPLES
        and d.get("cpu", LOAD_MAX_PCT) < LOAD_MAX_PCT
        and d.get("mem", LOAD_MAX_PCT) < LOAD_MAX_PCT
        for _, d in named)


def suppress_false_device_load(body, log=None, query=None):
    """Drop every chunk claiming high Omada device CPU/memory, plus the fix
    chunk that follows it, when every device it names averaged below
    LOAD_MAX_PCT over LOAD_WINDOW. On ANY failure the body is returned
    UNCHANGED."""
    try:
        prom_url = os.environ.get("PROM_URL", "").rstrip("/")
        if not prom_url and query is None:
            return body
        chunks = longhorn_verify._split_chunks(body)
        if not any(is_device_load_claim(c) for c in chunks):
            return body
        q = query or (lambda expr: _query_series(prom_url, expr))
        try:
            devs = _device_load(q)
        except Exception as e:  # noqa: BLE001 -- any fetch/parse failure: don't confirm
            if log:
                log("cilium-verify: prometheus omada load query failed (%s) "
                    "-- not confirmed" % e)
            return body

        def is_false(c):
            return is_device_load_claim(c) and _load_confirmed_calm(c, devs)

        kept, dropped = _drop_claims(chunks, is_false)
        if log:
            named = sorted(n for n, d in devs.items()
                           if any(_names_device(c, n, d.get("ip", ""))
                                  for c in chunks if is_device_load_claim(c)))
            log("cilium-verify: omada load avg(%s) %s -> dropped %d "
                "claim/fix chunk(s)"
                % (LOAD_WINDOW, ", ".join(
                    "%s cpu=%.1f mem=%.1f n=%d"
                    % (n, devs[n].get("cpu", -1), devs[n].get("mem", -1),
                       devs[n].get("n", 0)) for n in named) or "no named device",
                   dropped))
        if not dropped:
            return body
        return "\n\n".join(kept).rstrip()
    except Exception as e:  # noqa: BLE001
        if log:
            log("cilium-verify: omada load suppress failed (%s) -- passing "
                "body through unchanged" % e)
        return body


# --- Omada "0 clients" claims (OMADA_VERIFY_CLIENTS=true) --------------------
#
# omada_getGlobalDashboardOverview is documented as "without client data", yet
# its payload still carries totalClientNum / wiredClientNum / wirelessClientNum,
# always 0. The network-operator reads them as live: 2026-12-29 07:03 ET
# "omada/client_count=0 -- 12 devices connected but 0 wireless clients" (the 12
# was totalConnectedNum = 6 switches + 6 APs) while the omada-exporter read 40
# wireless and 147 wired clients.
#
# Ground truth: the omada-exporter's site-wide omada_client_connected_total,
# summed per connection_mode, has >= CLIENT_MIN_SAMPLES samples in CLIENT_WINDOW
# and its window MINIMUM is > 0 for the mode the chunk names (wireless, wired,
# or the total when it names neither). Those are site counts, so a chunk naming
# a specific Omada device (by device_name or device_ip) is never dropped, nor is
# one that also reports an AP/switch fault. A query failure, too few samples or
# any zero in the window keeps the chunk.
CLIENT_WINDOW = "30m"
CLIENT_MIN_SAMPLES = 3

_CLIENT_ZERO = re.compile(
    r"(?i)client[_ \t-]*(?:count|num)\w*[ \t]*[=:][ \t]*0(?!\.?\d)|"
    r"(?<![\d.,])(?:0|zero|no)[ \t]+(?:[\w-]+[ \t]+){0,2}clients?\b|"
    r"\bclients?(?:[ \t]+count)?[ \t]*(?:[:=][ \t]*|(?:is|are|of)[ \t]+)?"
    r"(?:0|zero|none)(?!\.?\d)"
)
_CLIENT_WIRELESS = re.compile(r"(?i)wireless|wi-?fi|\bwlan\b")
_CLIENT_WIRED = re.compile(r"(?i)(?<![\w-])wired\b")
_CLIENT_SYMPTOM = re.compile(
    r"(?i)unreachable|\boffline\b|disconnect|isolated|\bdown\b|\bflap|"
    r"heartbeat[ \t]+missed|adopt\w*[ \t]+fail"
)
_Q_CLIENT_SUM = "sum by (connection_mode) (omada_client_connected_total)"
Q_CLIENT_MIN = "min_over_time((%s)[%s:])" % (_Q_CLIENT_SUM, CLIENT_WINDOW)
Q_CLIENT_SAMPLES = "count_over_time((%s)[%s:])" % (_Q_CLIENT_SUM,
                                                   CLIENT_WINDOW)
Q_CLIENT_DEVICES = "max by (device_name, device_ip) (omada_device_cpu_percentage)"


def is_client_count_claim(chunk):
    chunk = _plain(chunk)
    return bool(_CLIENT_ZERO.search(chunk)
                and not _CLIENT_SYMPTOM.search(chunk))


def _client_counts(q):
    """{connection_mode: (window min, samples)}; "total" is the sum of modes,
    with the fewest samples of any mode."""
    mins = {l.get("connection_mode"): v for l, v in q(Q_CLIENT_MIN)}
    ns = {l.get("connection_mode"): v for l, v in q(Q_CLIENT_SAMPLES)}
    out = {m: (v, ns.get(m, 0)) for m, v in mins.items() if m}
    if out:
        out["total"] = (sum(v for v, _ in out.values()),
                        min(n for _, n in out.values()))
    return out


def _client_modes(chunk):
    modes = []
    if _CLIENT_WIRELESS.search(chunk):
        modes.append("wireless")
    if _CLIENT_WIRED.search(chunk):
        modes.append("wired")
    return modes or ["total"]


def _clients_confirmed_present(chunk, counts, devices):
    if any(_names_device(chunk, n, ip) for n, ip in devices):
        return False
    return all(m in counts and counts[m][1] >= CLIENT_MIN_SAMPLES
               and counts[m][0] > 0 for m in _client_modes(chunk))


def suppress_false_client_count(body, log=None, query=None):
    """Drop every chunk claiming the Omada site has 0 (wireless/wired)
    clients, plus the fix chunk that follows it, when the omada-exporter
    counted clients of that mode throughout CLIENT_WINDOW. On ANY failure the
    body is returned UNCHANGED."""
    try:
        prom_url = os.environ.get("PROM_URL", "").rstrip("/")
        if not prom_url and query is None:
            return body
        chunks = longhorn_verify._split_chunks(body)
        if not any(is_client_count_claim(c) for c in chunks):
            return body
        q = query or (lambda expr: _query_series(prom_url, expr))
        try:
            counts = _client_counts(q)
            devices = [(l.get("device_name", ""), l.get("device_ip", ""))
                       for l, _ in q(Q_CLIENT_DEVICES)]
            devices = [(n, ip) for n, ip in devices if n]
        except Exception as e:  # noqa: BLE001 -- any fetch/parse failure: don't confirm
            if log:
                log("cilium-verify: prometheus omada client query failed (%s) "
                    "-- not confirmed" % e)
            return body

        def is_false(c):
            return (is_client_count_claim(c)
                    and _clients_confirmed_present(_plain(c), counts, devices))

        kept, dropped = _drop_claims(chunks, is_false)
        if log:
            log("cilium-verify: omada clients min(%s) %s -> dropped %d "
                "claim/fix chunk(s)"
                % (CLIENT_WINDOW, ", ".join(
                    "%s=%d n=%d" % (m, v, n)
                    for m, (v, n) in sorted(counts.items())) or "no series",
                   dropped))
        if not dropped:
            return body
        return "\n\n".join(kept).rstrip()
    except Exception as e:  # noqa: BLE001
        if log:
            log("cilium-verify: omada client suppress failed (%s) -- passing "
                "body through unchanged" % e)
        return body


# --- "HTTPRoute has no ready endpoints" for replicas:0 workloads ------------
# (CILIUM_VERIFY_ZERO_REPLICAS=true)
#
# On-demand workloads (the vLLM StatefulSets) are `replicas: 0` in Git by
# design, so their Service has no endpoints and the HTTPRoute in front of it
# reports no ready backend. The agent pages that as an outage (2026-11-30 live
# e2e: vllm-coder-spark, vllm-llm4decompile-spark).
#
# Ground truth: kube-state-metrics desired replicas. A chunk is dropped only
# when it (a) claims a route/backend has no endpoints, (b) names at least one
# workload, matched by name (the Service and its workload share a name in this
# repo), and (c) EVERY workload it names has desired replicas == 0 in every
# namespace it exists in. Keeps the chunk when: a named workload has any
# replicas > 0; a named workload's series disagree across namespaces; the chunk
# names a Service that has no same-named workload (the join is not provable);
# the chunk names no known workload; or either query fails or comes back empty.
_ZR_ROUTE = re.compile(r"(?i)http[ \t_-]*route|\broutes?\b|\bbackends?\b")
_ZR_NO_ENDPOINTS = re.compile(
    r"(?i)\bno[ \t]+(?:\w+[ \t]+)?(?:endpoints?|backends?|upstreams?)\b|"
    r"\b(?:zero|0)[ \t]+(?:ready[ \t]+|healthy[ \t]+)?(?:endpoints?|backends?)\b|"
    r"\bendpoints?[ \t]+(?:are[ \t]+|is[ \t]+)?(?:empty|none|missing|0)\b|"
    r"\bempty[ \t]+endpoints?\b|\bnot[ \t]+ready\b.{0,20}\bendpoints?\b"
)
Q_ZR_STS = "kube_statefulset_replicas"
Q_ZR_DEPLOY = "kube_deployment_spec_replicas"
Q_ZR_SERVICES = "kube_service_info"


def is_zero_replica_candidate(chunk):
    chunk = _plain(chunk)
    return bool(_ZR_ROUTE.search(chunk) and _ZR_NO_ENDPOINTS.search(chunk))


def _zr_names(series, label):
    """{name: [replicas, ...]} for one kube-state-metrics series list."""
    out = {}
    for labels, v in series:
        n = labels.get(label)
        if n:
            out.setdefault(n, []).append(v)
    return out


def _zr_workloads(q):
    """({workload: [desired replicas per namespace/kind]}, {service names}).
    Raises on a failed query; an empty workload map is returned as-is so the
    caller can keep the chunk."""
    wl = {}
    for expr, label in ((Q_ZR_STS, "statefulset"), (Q_ZR_DEPLOY, "deployment")):
        for n, vals in _zr_names(q(expr), label).items():
            wl.setdefault(n, []).extend(vals)
    services = set(_zr_names(q(Q_ZR_SERVICES), "service"))
    return wl, services


def _mentions(chunk, name):
    return bool(re.search(r"(?i)(?<![\w-])%s(?![\w-])" % re.escape(name), chunk))


def _zero_replicas_confirmed(chunk, wl, services):
    named = [n for n in wl if _mentions(chunk, n)]
    if not named:
        return False
    # A named Service with no same-named workload: can't prove the join.
    if any(_mentions(chunk, s) and s not in wl for s in services
           if len(s) > 3 and "-" in s):
        return False
    return all(wl[n] and all(v == 0 for v in wl[n]) for n in named)


def suppress_false_zero_replica_routes(body, log=None, query=None):
    """Drop every chunk claiming an HTTPRoute/backend has no ready endpoints,
    plus the fix chunk that follows it, when every workload it names is scaled
    to zero in desired state. On ANY failure the body is returned UNCHANGED."""
    try:
        prom_url = os.environ.get("PROM_URL", "").rstrip("/")
        if not prom_url and query is None:
            return body
        chunks = longhorn_verify._split_chunks(body)
        if not any(is_zero_replica_candidate(c) for c in chunks):
            return body
        q = query or (lambda expr: _query_series(prom_url, expr))
        try:
            wl, services = _zr_workloads(q)
        except Exception as e:  # noqa: BLE001 -- any fetch/parse failure: don't confirm
            if log:
                log("cilium-verify: prometheus replicas query failed (%s) "
                    "-- not confirmed" % e)
            return body

        def is_false(c):
            return (is_zero_replica_candidate(c)
                    and _zero_replicas_confirmed(c, wl, services))

        kept, dropped = _drop_claims(chunks, is_false)
        if log:
            log("cilium-verify: no-endpoints claims vs desired replicas "
                "(%d workloads known) -> dropped %d claim/fix chunk(s)"
                % (len(wl), dropped))
        if not dropped:
            return body
        return "\n\n".join(kept).rstrip()
    except Exception as e:  # noqa: BLE001
        if log:
            log("cilium-verify: zero-replica suppress failed (%s) -- passing "
                "body through unchanged" % e)
        return body
