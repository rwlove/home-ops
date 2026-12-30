#!/usr/bin/env python3
"""alert-agent-bridge — AlertManager webhook -> kagent observability-operator enrichment.

The event-driven counterpart to the scheduled triage crons. AlertManager POSTs a firing
alert group here; the bridge asks the in-cluster observability-operator agent to triage it
(read-only, local model, and it may delegate a domain deep-dive to a specialist via A2A),
then sends ONE supplemental email with the agent's finding via notify-mcp (/send). It does
NOT replace the alert's own page — AlertManager still routes the alert to its own receiver
in parallel (the route that forwards here uses continue: true). The email is quiet context
alongside the alert itself, which was the pager.

Design points:
  * ACK the webhook immediately (202) and do the slow agent call on a background thread —
    AlertManager's webhook client times out in seconds and would retry (duplicate work)
    if we blocked on the ~1-2 min agent inference.
  * A bounded worker semaphore caps concurrent agent calls so an alert storm can't spawn
    unbounded threads or hammer the local model; excess groups are dropped with a log
    (the alert still paged via AlertManager).
  * Deterministic pre-gather (Prometheus): for pod-scoped alerts we fetch the hard
    signal the local model most reliably fails to construct on its own — restart count,
    the pod's NODE, and that node's temperature / load / CPU — and hand it to the agent
    as evidence. This front-loads the node-health chain that distinguishes "the pod is
    broken" from "the node is broken" (the failure mode a symptom-only triage misses).
    Logs stay with the agent (it has query_loki_logs and fetching-by-pod is trivial).
  * Extended-resource backstop: a Pending pod blocked on a device-plugin resource
    ("Insufficient gpu.intel.com/i915", or UnexpectedAdmissionError "no healthy devices")
    is misread as a label/taint/capacity problem unless the resource's node ALLOCATABLE
    is checked (2026-11-29: every Intel node had allocatable 0 because the device plugin
    had stopped registering). The pre-gather puts that number in front of the agent, and
    a send-gate (_ext_resource_gate) flags any reply that cites such a failure without
    checking allocatable, prepending the live per-node values. Same fail-open,
    deterministic-backstop pattern as the *_verify.py gates in local-cron.
  * OOM limit-bump backstop: for OOM/memory alerts the pre-gather adds the numbers that
    show a bigger limit would not help (process RSS far below the limit while page cache
    fills the cgroup, a steady climb that each kill resets, an image change in the last
    7d), and a send-gate (_oom_limit_gate) prepends them to any reply that still advises
    raising the memory limit (2026-12-27: both such proposals that day were wrong).
  * Node-maintenance check: when the alerted pod (or, for a probe alert, the pods behind
    its <svc>.<ns>.svc target) ran on a node that was cordoned or rebooted in the last 2h,
    the pre-gather and the email say so, and a planned drain/reboot is held like a
    TRANSIENT verdict (2026-12-27 OllamaWedged: a worker7 reboot read as a model warm-up).
  * Problems-only send-gates. Before sending, the bridge waits, then re-checks that at
    least one alert in the group is still FIRING (_still_active): its expression still
    matches AND Prometheus still has it firing, so an alert that resolved and went back
    to pending is not enriched as if it were live. The agent also opens its reply with a
    VERDICT line, and a NOISE verdict is not emailed (_split_verdict). A TRANSIENT
    verdict (likely to clear on its own) is held for TRANSIENT_WAIT_SECONDS on a timer,
    then re-checked with _still_active and sent only if the alert is still firing. The
    page already went out via AlertManager, so these gates drop only supplemental context.
  * Enrichment is best-effort: any failure (incl. every Prometheus query) is logged and
    degrades gracefully — the agent still gets the alert, never a crash.

Stdlib only. Config via env:
  OBSERVABILITY_AGENT_URL   default http://kagent-controller.ai:8083/mcp
  AGENT                     real kagent Agent CR name; default observability-operator
  AGENT_TIMEOUT_SECONDS     default 400
  MAX_INFLIGHT              default 2
  MAX_ALERTS_PER_GROUP      default 8
  PROM_URL                  Prometheus base URL for pre-gather; unset -> pre-gather off
  PREGATHER_TIMEOUT_SECONDS default 8 (per Prometheus query)
  RECHECK_DELAY_SECONDS     default 60; settle time before the resolved-before-send recheck
  TRANSIENT_WAIT_SECONDS    default 900; hold time for a TRANSIENT verdict; 0 = send at once
  MAX_TRANSIENT_PENDING     default 16; held notes beyond this are sent at once (fail open)
  ENRICH_COOLDOWN_SECONDS   default 86400; an alert enriched once is skipped for this long; 0 = off
  NOTIFY_URL                default http://notify-mcp.mcp-system:8060/send (no auth)
  AGENT_NAME                default observability-operator (notify-mcp theme + sender)
"""
import datetime
import json
import os
import re
import sys
import threading
import time
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    from zoneinfo import ZoneInfo
    _ET = ZoneInfo("America/New_York")
except Exception:  # noqa: BLE001 -- no tzdb (k8tz normally mounts one): pod's local zone
    _ET = None

# kagent 1.0's ATE rewrite removed the per-agent Deployment + Service + raw-A2A
# endpoint this used to speak (http://<agent>.ai:8080/, message/send). Agents
# now run as transient sandboxed Actors; the only HTTP surface the controller
# exposes for invoking one is its own built-in MCP server (tools/call ->
# invoke_agent, kagent-dev/kagent#1160 — the same endpoint Claude Code uses via
# kagent-mcp.${SECRET_DOMAIN}/mcp). See local-cron/app/resources/a2a_client.py
# for the sibling client this mirrors (shared contract, not shared code — this
# bridge is intentionally dependency-free, no local-cron ConfigMap to import).
AGENT_URL = os.environ.get("OBSERVABILITY_AGENT_URL", "http://kagent-controller.ai:8083/mcp")
AGENT = os.environ.get("AGENT", "observability-operator")
AGENT_TIMEOUT = int(os.environ.get("AGENT_TIMEOUT_SECONDS", "400"))
MAX_INFLIGHT = int(os.environ.get("MAX_INFLIGHT", "2"))
MAX_ALERTS = int(os.environ.get("MAX_ALERTS_PER_GROUP", "8"))
PROM_URL = os.environ.get("PROM_URL", "")
PREGATHER_TIMEOUT = int(os.environ.get("PREGATHER_TIMEOUT_SECONDS", "8"))
RECHECK_DELAY = int(os.environ.get("RECHECK_DELAY_SECONDS", "60"))
TRANSIENT_WAIT = int(os.environ.get("TRANSIENT_WAIT_SECONDS", "900"))
MAX_TRANSIENT_PENDING = int(os.environ.get("MAX_TRANSIENT_PENDING", "16"))
ENRICH_COOLDOWN = int(os.environ.get("ENRICH_COOLDOWN_SECONDS", "86400"))
NOTIFY_URL = os.environ.get("NOTIFY_URL", "http://notify-mcp.mcp-system:8060/send")
AGENT_NAME = os.environ.get("AGENT_NAME", "observability-operator")

# Caps on how much we pre-gather per group, so an alert storm can't fan out queries.
MAX_PREGATHER_PODS = 5
MAX_PREGATHER_NODES = 4
MAX_PREGATHER_RESOURCES = 3

_sem = threading.BoundedSemaphore(MAX_INFLIGHT)
_transient_lock = threading.Lock()
_transient_pending = 0
_claimed_lock = threading.Lock()
_claimed = {}  # alert fingerprint -> time.time() it was last taken for enrichment

# English-only send-gate. The local model intermittently drifts into a non-English
# language mid-reply despite the prompt contract (seen live 2026-11-16: a full-Chinese
# FluxHelmReleaseStalled enrichment reached Rob's inbox). Rob reads English only, so a
# CJK-bearing body must NEVER reach the email sink. This is the SAME deterministic gate
# the scheduled triage harness already enforces (local-cron/app/resources/triage_run.py,
# home-ops#15899) — the bridge is intentionally dependency-free (no shared import), so
# the mechanism is mirrored inline, not imported. Fixing this in the harness rather than
# by prompt-steering alone is the standing rule: the local model won't reliably obey the
# instruction, so the send path must enforce it. Ranges are integer codepoints so the
# source stays plain ASCII; threshold >=3 clears an odd stray fullwidth glyph while
# catching any real drift (which runs to hundreds of CJK chars).
_CJK_RANGES = (
    (0x3040, 0x30FF),  # Hiragana + Katakana
    (0x3400, 0x4DBF),  # CJK Unified Ext-A
    (0x4E00, 0x9FFF),  # CJK Unified
    (0xAC00, 0xD7AF),  # Hangul syllables
    (0xFF00, 0xFFEF),  # Halfwidth + Fullwidth forms
)
_CJK = re.compile(
    "[" + "".join("%s-%s" % (chr(lo), chr(hi)) for lo, hi in _CJK_RANGES) + "]")

# Corrective preface for the single re-ask when the first reply drifted non-English.
_CORRECTIVE_PREFACE = (
    "Your previous reply contained non-English (CJK) text. Reply in ENGLISH ONLY — "
    "every word, plain ASCII, no exceptions. Now redo the triage:\n\n"
)


# kagent reports a run that ended in a model/backend error as an ordinary text
# result prefixed "agent run failed:" rather than as a JSON-RPC error. 2026-12-12
# (the OOMKilled enrichment): the agent's tool loop grew to 269,826 tokens, past
# the Spark window (262,144) and the P40 fallback's cap, litellm returned 400, and
# with no VERDICT line the fail-open path mailed "agent run failed: ... 400 Bad
# Request" as the enrichment. Anchored on the prefix so a reply that DISCUSSES an
# HTTP 400 is not mistaken for one. kagent 1.1.x returns the envelope with no detail
# at all, the bare "agent run failed" (2026-12-30 FluxHelmReleaseStalled: a context
# overflow mailed as that one line), so the whole reply equal to it counts too.
_AGENT_RUN_FAILED = "agent run failed"


def is_agent_run_failure(text):
    """True when the reply is kagent's run-failure envelope, not an agent answer."""
    t = (text or "").strip().lower()
    return t.rstrip(".") == _AGENT_RUN_FAILED or t.startswith(_AGENT_RUN_FAILED + ":")


def is_non_english(text):
    """True when the reply carries a meaningful amount of CJK text — the known
    local-model language-drift failure. Re-asked once, then suppressed."""
    return len(_CJK.findall(text)) >= 3


def log(msg):
    print("alert-agent-bridge: %s" % msg, flush=True)


def _firing(payload):
    """Extract firing alerts as compact dicts (name, ns, severity, text, pod, node)."""
    out = []
    for a in payload.get("alerts", []):
        if a.get("status") != "firing":
            continue
        lbl = a.get("labels", {}) or {}
        ann = a.get("annotations", {}) or {}
        text = ann.get("description") or ann.get("summary") or ann.get("message") or ""
        # A kube-state-metrics series with no container label of its own (e.g.
        # kube_pod_status_ready) inherits the SCRAPE TARGET's container label —
        # container="kube-state-metrics". Passed through, the model reads the exporter as
        # the failing workload (2026-11-21 SparkVllmDriverPodDown) and the memory
        # pre-gather scopes to the wrong container. A container named after the series'
        # own job/service is the exporter's identity, never the workload's: drop it.
        container = lbl.get("container", "")
        if container and container in (lbl.get("job"), lbl.get("service")):
            container = ""
        out.append({
            "alertname": lbl.get("alertname", "?"),
            "namespace": lbl.get("namespace", ""),
            "severity": lbl.get("severity", ""),
            "text": text,
            "pod": lbl.get("pod", ""),
            "node": lbl.get("node", ""),
            "container": container,
            "labels": lbl,
            "expr": _generator_expr(a.get("generatorURL", "")),
            "fingerprint": a.get("fingerprint") or json.dumps(sorted(lbl.items())),
        })
    return out


def _generator_expr(url):
    """The alert rule's PromQL, recovered from AlertManager's generatorURL
    (…/graph?g0.expr=<expr>&g0.tab=1). '' when absent or unparseable."""
    try:
        q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        return (q.get("g0.expr") or [""])[0]
    except Exception:  # noqa: BLE001
        return ""


def _matches(series, alert_labels, ignore=("__name__",)):
    """True when every label on a result series is on the alert with the same value. The
    alert carries the series' labels plus rule labels (and any external labels), so the
    series side is the subset."""
    return all(alert_labels.get(k) == v for k, v in series.items() if k not in ignore)


def _promql_str(value):
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _still_active(alerts):
    """Re-check each alert NOW and report whether any alert in the group is still firing.
    Returns True / False, or None when it can't tell (no Prometheus, no expr, a query
    failure) — callers fail OPEN on None.

    An alert counts as active only when BOTH hold:
      * Its rule expression still matches. ALERTS lags the underlying series by a
        rule-evaluation interval, and the race here is seconds wide (2026-11-21: the pod
        went Ready 48s before the email, the series flipped ~10s AFTER it, ALERTS later
        still), so a cleared expression is the fastest "resolved" signal.
      * ALERTS still has it firing. A true expression alone is not enough: an alert that
        resolved and whose condition came back is pending again, with its `for:`
        restarted (2026-11-30 LokiRequestLatency: resolved ~03:35, condition true again at
        03:36, so the email went out while the alert was not firing). If it fires again,
        AlertManager sends a new group and that one is enriched.
    If the expression still matches but ALERTS can't be read, the alert counts as active."""
    if not PROM_URL:
        return None
    known = False
    for a in alerts[:MAX_ALERTS]:
        expr = a.get("expr")
        if not expr:
            continue
        series = _prom_opt(expr)
        if series is None:
            log("recheck query failed for %s" % a["alertname"])
            continue
        known = True
        lbl = a.get("labels") or {}
        if not any(_matches(m, lbl) for m, _ in series):
            continue
        firing = _prom_opt('ALERTS{alertname="%s",alertstate="firing"}'
                           % _promql_str(a["alertname"]))
        if firing is None or any(_matches(m, lbl, ("__name__", "alertstate"))
                                 for m, _ in firing):
            return True
    return False if known else None


# Verdict send-gate. Rob's rule for watcher/triage email: problems only, never an
# all-clear roster or a "no action needed" note; no problem means no email. The agent
# opens its reply with a VERDICT line. NOISE is not sent (the page already went out via
# AlertManager), ACTIONABLE is sent with the line stripped, TRANSIENT is held and re-checked
# (_defer_transient), and a missing or garbled line sends the reply unchanged (fail open).
# Tolerates stray markdown around the line, and up to VERDICT_PREAMBLE_LINES lines of
# preamble before it: 2026-12-27 OllamaWedged opened "OllamaWedged triage — focusing on the
# listed alert." and put VERDICT: TRANSIENT on line 2, so the parse failed open and the note
# skipped the hold it would have been dropped by (the probe recovered ~2 min after the send).
_VERDICT = re.compile(
    r"^[ \t*_#>`]*VERDICT[\s*_`]*:[\s*_`]*(ACTIONABLE|TRANSIENT|NOISE)\b[^\n]*(?:\n|\Z)",
    re.IGNORECASE | re.MULTILINE)
VERDICT_PREAMBLE_LINES = 2


def _split_verdict(text):
    """(verdict, body). verdict is 'actionable', 'transient' or 'noise', or None when no
    VERDICT line starts one of the reply's first few lines, in which case body is the reply
    unchanged. The preamble before the line is dropped with it."""
    m = _VERDICT.search(text or "")
    if not m or sum(1 for ln in text[:m.start()].splitlines()
                    if ln.strip()) > VERDICT_PREAMBLE_LINES:
        return None, text
    return m.group(1).lower(), text[m.end():].lstrip()


def _prom_opt(query):
    """Prometheus instant query -> list of (labels, value_str), or None when Prometheus
    could not answer (unset, unreachable, error status). [] means it answered: no series.
    Callers that must tell 'no data' from 'no answer' (the extended-resource gate: an
    absent series is evidence, a failed query is not) use this; the rest use _prom."""
    if not PROM_URL:
        return None
    try:
        url = PROM_URL.rstrip("/") + "/api/v1/query?" + urllib.parse.urlencode({"query": query})
        with urllib.request.urlopen(url, timeout=PREGATHER_TIMEOUT) as r:
            d = json.loads(r.read().decode())
        if d.get("status") != "success":
            return None
        return [(x.get("metric", {}) or {}, (x.get("value") or [None, ""])[1])
                for x in (d.get("data", {}) or {}).get("result", [])]
    except Exception as e:  # noqa: BLE001
        log("prom query failed (%s): %r" % (query[:60], e))
        return None


def _prom(query):
    """Prometheus instant query -> list of (labels, value_str). [] on any failure."""
    return _prom_opt(query) or []


def _first(rows):
    return rows[0][1] if rows else None


def _pregather(alerts):
    """Deterministic Prometheus evidence for pod-scoped alerts: restarts, the pod's node,
    and that node's temp/load/cpu. Returns a compact text block, or '' (best-effort)."""
    if not PROM_URL:
        return ""
    lines = []
    nodes = []          # ordered, deduped full nodenames
    seen_pods = set()
    for a in alerts[:MAX_ALERTS]:
        ns, pod = a.get("namespace"), a.get("pod")
        container = a.get("container") or ""
        if not pod or (ns, pod) in seen_pods:
            continue
        seen_pods.add((ns, pod))
        if len(seen_pods) > MAX_PREGATHER_PODS:
            break
        sel = 'namespace="%s",pod="%s"' % (ns, pod)
        restarts = _first(_prom('max(kube_pod_container_status_restarts_total{%s})' % sel))
        info = _prom('kube_pod_info{%s}' % sel)
        node = (info[0][0].get("node") if info else "") or a.get("node") or ""
        # Memory limit + recent peaks: the numbers an OOM triage needs but can't infer.
        # cgroup usage_bytes is what the OOM killer actually enforces against memory.max;
        # working_set_bytes excludes reclaimable page cache, so a page-cache-driven OOM
        # (heavy file I/O, par2/unpack of large files) pins usage at the limit while
        # working_set reads far below the limit. Citing working_set alone is structurally
        # blind to that failure mode. Pull BOTH; scope to the alert's container when known,
        # else pod-wide.
        csel = sel + (',container="%s"' % container if container else ',container!=""')
        lim = _first(_prom('max(kube_pod_container_resource_limits{%s,resource="memory"})' % csel))
        peak = _first(_prom('max(max_over_time(container_memory_usage_bytes{%s}[30m]))' % csel))
        wss = _first(_prom('max(max_over_time(container_memory_working_set_bytes{%s}[30m]))' % csel))
        seg = "  %s/%s:" % (ns, pod)
        if container:
            seg += " container=%s" % container
        if restarts is not None:
            seg += " restarts=%s" % str(restarts).split(".")[0]
        if node:
            seg += " node=%s" % node.split(".")[0]
            if node not in nodes:
                nodes.append(node)
        try:
            if peak is not None and lim is not None:
                seg += " mem_usage_peak=%dMi/limit=%dMi" % (
                    round(float(peak) / 1048576), round(float(lim) / 1048576))
            elif peak is not None:
                seg += " mem_usage_peak=%dMi" % round(float(peak) / 1048576)
            if wss is not None:
                seg += " working_set_peak=%dMi" % round(float(wss) / 1048576)
        except (TypeError, ValueError):
            pass
        lines.append(seg)

    for node in nodes[:MAX_PREGATHER_NODES]:
        inst = '%s.*' % node  # node-exporter instance is "<node>:9100"
        temp = _first(_prom('max(node_hwmon_temp_celsius{instance=~"%s"})' % inst))
        load = _first(_prom('max(node_load1{instance=~"%s"})' % inst))
        cpu = _first(_prom('1 - avg(rate(node_cpu_seconds_total{instance=~"%s",mode="idle"}[5m]))' % inst))
        parts = []
        try:
            if temp is not None:
                parts.append("temp=%d°C" % round(float(temp)))
            if load is not None:
                parts.append("load1=%.1f" % float(load))
            if cpu is not None:
                parts.append("cpu=%d%%" % round(float(cpu) * 100))
        except (TypeError, ValueError):
            pass
        if parts:
            lines.append("  node %s: %s" % (node.split(".")[0], ", ".join(parts)))

    for a in _oom_targets(alerts):
        lines.extend("  " + f for f in _oom_findings(*a))
    lines.extend("  " + f for f, _ in _maintenance_findings(alerts))

    if not lines:
        return ""
    return (
        "\n\nPre-gathered evidence (Prometheus, live):\n" + "\n".join(lines) +
        "\n(A node at temp>=90°C or load1 far above its core count means the NODE may "
        "be the cause, not the pod. For an OOMKilled/memory alert the relevant comparison "
        "is the pod's mem_usage_peak (cgroup-enforced) vs its limit above — NOT "
        "working_set_peak, which excludes reclaimable page cache. usage_peak at or near the "
        "limit while working_set_peak is far below means a page-cache-driven OOM under heavy "
        "file I/O, not a contradiction: a bigger limit only holds more cache, so find the "
        "I/O path that fills it. A line saying the pod's node was cordoned or rebooted in "
        "the last hours means the outage is node maintenance: say so, and do not blame the "
        "workload or its history. A healthy node "
        "does NOT rule out a per-container cgroup-limit OOM. If a pod is unhealthy, pull its "
        "failing container's logs via Loki to confirm before concluding.)"
    )


# --- OOM limit-bump gate ------------------------------------------------------------------
# 2026-12-27: two OOM enrichments proposed "raise the memory limit ~50%" and both were
# wrong. The health PostgREST sidecars climbed ~30Mi/h from start to their 160Mi limit
# after an image bump (v18 sizes its GC nursery per host core), so 256Mi only delays the
# next kill. The garage-replica job's cgroup filled with NFS page cache while rclone's own
# RSS was ~175Mi of 2Gi, so a bigger limit only holds more cache. Each case is one or two
# Prometheus numbers the model did not weigh. The pre-gather puts them in the prompt, and
# a send-gate flags a reply that still advises a limit bump against them.
_OOM_ALERT = re.compile(r"(?i)oom|memory")
# Within one sentence: a dot ends it unless a word character follows (resources.limits.memory).
_SAME_SENTENCE = r"(?:[^.\n]|\.(?=\w))"
_BUMP_VERB = r"\b(?:bump\w*|rais\w*|increas\w*|doubl\w*|grow\w*)\b"
_MEM_LIMIT = (r"(?:\b(?:memory|mem)\b" + _SAME_SENTENCE +
              r"{0,40}?\b(?:limits?|ceiling|requests?)\b|\blimits\.memory\b)")
# Verb then field ("raise the memory limit"), field then verb ("inspect
# resources.limits.memory ..., bump it by ~50%"), or an explicit 160Mi -> 256Mi.
_LIMIT_BUMP = re.compile(
    r"(?i)" + _BUMP_VERB + _SAME_SENTENCE + r"{0,80}?" + _MEM_LIMIT +
    r"|" + _MEM_LIMIT + _SAME_SENTENCE + r"{0,80}?" + _BUMP_VERB +
    r"|\blimits\.memory\b" + _SAME_SENTENCE + r"{0,60}?\bto\s+~?\d+\s*[MG]i"
    r"|\b\d+\s*Mi\s*(?:->|→|to)\s*~?\d+\s*[MG]i\b")
CACHE_RSS_RATIO = 0.5      # rss_peak below this share of the limit...
CACHE_USAGE_RATIO = 0.9    # ...while cgroup usage reached this share: cache filled it
CLIMB_MIB_PER_H = 5.0      # working-set slope that counts as a steady climb
CLIMB_MIN_RESTARTS = 2     # ...and was killed at least this often in 24h


def _workload(pod):
    """Owner-name prefix of a pod: deployment, statefulset, job/cronjob, daemonset."""
    base = re.sub(r"-[a-z0-9]{5}$", "", pod)
    return re.sub(r"-(?:[a-z0-9]{8,10}|\d+)$", "", base) or pod


def _oom_targets(alerts):
    """(namespace, pod, container) for each memory/OOM alert that names a container."""
    out = []
    for a in alerts[:MAX_ALERTS]:
        if not _OOM_ALERT.search(a.get("alertname", "") + " " + a.get("text", "")):
            continue
        t = (a.get("namespace", ""), a.get("pod", ""), a.get("container", ""))
        if all(re.fullmatch(r"[a-z0-9][a-z0-9.-]*", v) for v in t) and t not in out:
            out.append(t)
    return out[:MAX_PREGATHER_PODS]


def _mib(v):
    return float(v) / 1048576


def _image_short(image):
    return image.split("@")[0].rsplit("/", 1)[-1]


def _fmt_et(ts):
    dt = datetime.datetime.fromtimestamp(float(ts), _ET)
    return dt.strftime("%m-%d %H:%M ") + (dt.tzname() or "local")


def _oom_findings(ns, pod, container):
    """Evidence lines showing that a bigger memory limit would not fix this OOM. Empty
    when the numbers look like plain undersizing, or Prometheus can't say."""
    csel = 'namespace="%s",pod="%s",container="%s"' % (ns, pod, container)
    wsel = 'namespace="%s",pod=~"%s-.*",container="%s"' % (ns, _workload(pod), container)
    lim = _first(_prom('max(kube_pod_container_resource_limits{%s,resource="memory"})' % csel))
    if lim is None or float(lim) <= 0:
        return []
    lim = _mib(lim)
    who = "%s/%s %s" % (ns, pod, container)
    out = []
    rss = _first(_prom('max(max_over_time(container_memory_rss{%s}[6h]))' % csel))
    usage = _first(_prom('max(max_over_time(container_memory_usage_bytes{%s}[6h]))' % csel))
    if rss is not None and usage is not None:
        rss, usage = _mib(rss), _mib(usage)
        if rss < CACHE_RSS_RATIO * lim and usage >= CACHE_USAGE_RATIO * lim:
            out.append(
                "%s: process RSS peaked at %dMi (%d%% of the %dMi limit) while cgroup usage "
                "reached %dMi. Page cache (dirty or writeback file pages) filled the cgroup, "
                "so a bigger limit holds more cache. Look at the write path (a slow NFS or "
                "disk target) instead." % (who, round(rss), round(100 * rss / lim),
                                            round(lim), round(usage)))
    # Median 30m slope over 6h, then the median across container instances (each restart
    # is a new cAdvisor series). A plain deriv over a window that spans a kill reads the
    # sawtooth as a slope of hundreds of Mi/h (2026-12-27 health: 495 vs a true ~30).
    slope = _first(_prom('quantile(0.5, quantile_over_time(0.5, deriv('
                         'container_memory_working_set_bytes{%s}[30m])[6h:5m]))' % csel))
    kills = _first(_prom('sum(increase(kube_pod_container_status_restarts_total{%s}[24h]))'
                         % wsel))
    if slope is not None and kills is not None:
        per_h = _mib(slope) * 3600
        # lim / per_h >= 1h: a climb that takes hours to reach the limit is growth; one
        # that hits it within minutes of start is startup demand, where more limit helps.
        if (per_h >= CLIMB_MIB_PER_H and lim / per_h >= 1
                and float(kills) >= CLIMB_MIN_RESTARTS):
            out.append(
                "%s: working set climbs a steady ~%dMi/h and was restarted %d times in 24h. "
                "Each kill resets the climb, so a 50%% bigger limit (%dMi) only moves the "
                "next kill to ~%.0fh after start. Find what grows." % (
                    who, round(per_h), round(float(kills)), round(lim * 1.5),
                    lim * 1.5 / per_h))
    # The alerted pod may already be replaced, so "current" is whatever image the workload
    # runs now, and "old" is any other image it ran in the last 7d.
    # image_spec, not image: with digest-pinned tags kube-state-metrics reports image as
    # repo@sha256 only, and the tag lives in image_spec.
    seen = {m.get("image_spec", "") for m, _ in _prom(
        'max by (image_spec) (max_over_time(kube_pod_container_info{%s}[7d]))' % wsel)} - {""}
    live = {m.get("image_spec", "") for m, _ in _prom(
        'max by (image_spec) (kube_pod_container_info{%s})' % wsel)} - {""}
    old = sorted(seen - live)
    if old and len(live) == 1:
        last = _first(_prom('max(max_over_time(timestamp(kube_pod_container_info'
                            '{%s,image_spec="%s"})[7d:10m]))' % (wsel, _promql_str(old[-1]))))
        when = ", last seen %s" % _fmt_et(last) if last is not None else ""
        out.append(
            "%s: image changed in the last 7d (%s -> %s%s). Check whether the OOMs started "
            "with it before resizing." % (who, ", ".join(_image_short(i) for i in old),
                                          _image_short(next(iter(live))), when))
    return out


def _advises_limit_bump(text):
    """True when the text recommends raising a memory limit (not when it says not to)."""
    for m in _LIMIT_BUMP.finditer(text or ""):
        if not _NEGATION.search(text[max(0, m.start() - 40):m.start()]):
            return True
    return False


def _oom_limit_gate(text, alerts):
    """Send-gate: a reply to an OOM/memory alert that advises raising the memory limit while
    the evidence says the limit is not the problem (page cache filled the cgroup, a steady
    climb that each kill resets, or a recent image change) gets that evidence prepended. The
    agent's own text is kept verbatim. FAIL OPEN: any error returns the text unchanged."""
    try:
        if not _advises_limit_bump(text):
            return text
        findings = [f for t in _oom_targets(alerts) for f in _oom_findings(*t)]
        if not findings:
            log("oom gate: limit-bump advice, no contrary evidence")
            return text
        log("oom gate: flagged limit-bump advice (%d findings)" % len(findings))
        head = ["LIMIT BUMP UNLIKELY TO FIX (automated check): the note below advises a "
                "bigger memory limit, but:"] + ["- " + f for f in findings]
        return "\n".join(head) + "\n\n--- agent note (unverified) ---\n" + text
    except Exception as e:  # noqa: BLE001 -- a gate bug must not eat the enrichment
        log("oom gate failed (%r) — enrichment passed through unchanged" % e)
        return text


# --- Node-maintenance check ---------------------------------------------------------------
# 2026-12-27 OllamaWedged: worker7 was drained and rebooted, so ollama-0 (pinned to its P40)
# had nowhere to run for ~15 min and every probe failed. The enrichment called it a slow model
# warm-up and walked through an old OOM history. One query answers it: the node the pod ran on
# booted minutes ago and was cordoned. Probe alerts carry no pod label, so the target is also
# recovered from a <service>.<namespace>.svc host in the probe's instance/target label.
MAINT_WINDOW_SECONDS = 7200
_SVC_HOST = re.compile(r"\b([a-z0-9](?:[-a-z0-9]*[a-z0-9])?)\.([a-z0-9](?:[-a-z0-9]*[a-z0-9])?)"
                       r"\.svc\b")
_DNS_LABEL = re.compile(r"[a-z0-9](?:[-a-z0-9.]*[a-z0-9])?")


def _maint_targets(alerts):
    """(namespace, pod regex, display name) per alert: its pod label, else the pods named after
    the service in a <svc>.<ns>.svc probe target (a StatefulSet/Deployment pod is <svc>-...)."""
    out = []
    for a in alerts[:MAX_ALERTS]:
        lbl = a.get("labels") or {}
        ns, pod = a.get("namespace", ""), a.get("pod", "")
        if pod and _DNS_LABEL.fullmatch(pod) and _DNS_LABEL.fullmatch(ns):
            t = (ns, re.escape(pod), "%s/%s" % (ns, pod))
        else:
            m = None
            for k in ("instance", "target", "url", "service_url"):
                m = _SVC_HOST.search(lbl.get(k, ""))
                if m:
                    break
            if not m:
                continue
            svc, sns = m.group(1), m.group(2)
            t = (sns, "%s|%s-.*" % (re.escape(svc), re.escape(svc)), "%s/%s" % (sns, svc))
        if t not in out:
            out.append(t)
    return out[:MAX_PREGATHER_PODS]


def _node_of(labels):
    """kube node name from a node-exporter series (instance "<node>:9100")."""
    return (labels.get("nodename") or labels.get("kubernetes_node")
            or labels.get("instance", "").rsplit(":", 1)[0])


def _maintenance_findings(alerts):
    """[(line, planned)] for each alert target whose node booted or was cordoned in the last
    MAINT_WINDOW_SECONDS. planned = the node was cordoned (a drain), not just rebooted. []
    when nothing lines up or Prometheus can't say. FAIL OPEN: errors return []."""
    try:
        targets = _maint_targets(alerts)
        if not targets:
            return []
        w = "%ds" % MAINT_WINDOW_SECONDS
        booted = {}
        for m, v in _prom('max by (instance, nodename) (node_boot_time_seconds > time() - %d)'
                          % MAINT_WINDOW_SECONDS):
            if _node_of(m):
                booted[_node_of(m)] = v
        cordoned = {m.get("node") for m, _ in _prom(
            'max by (node) (max_over_time(kube_node_spec_unschedulable[%s])) == 1' % w)}
        still = {m.get("node") for m, _ in _prom(
            'max by (node) (kube_node_spec_unschedulable) == 1')}
        if not booted and not cordoned:
            return []
        out = []
        for ns, rx, who in targets:
            sel = 'namespace="%s",pod=~"%s"' % (ns, _promql_str(rx))
            nodes = sorted({m.get("node", "") for m, _ in _prom(
                'max by (node) (max_over_time(kube_pod_info{%s,node!=""}[%s]))' % (sel, w))}
                - {""})
            hit = [n for n in nodes if n in booted or n in cordoned]
            if not hit:
                continue
            created = sorted(float(v) for _, v in _prom(
                'max by (pod, uid) (kube_pod_created{%s} > time() - %d)'
                % (sel, MAINT_WINDOW_SECONDS)))
            for n in hit:
                did = []
                if n in cordoned:
                    did.append("is still cordoned" if n in still else "was cordoned (drained)")
                if n in booted:
                    did.append("rebooted at %s" % _fmt_et(booted[n]))
                line = "%s: node %s %s in the last %dh" % (
                    who, _short(n), " and ".join(did), MAINT_WINDOW_SECONDS // 3600)
                if created:
                    line += "; the pod was recreated at %s" % _fmt_et(created[-1])
                planned = n in cordoned
                line += (". This lines up with node maintenance (drain/reboot), not a fault in "
                         "the workload." if planned else
                         ". No cordon was seen, so the reboot may have been unplanned: check "
                         "the node.")
                out.append((line, planned))
        return out
    except Exception as e:  # noqa: BLE001 -- best-effort evidence
        log("maintenance check failed: %r" % e)
        return []


def _maintenance_note(text, findings):
    """Prepend the maintenance evidence to the agent's note (kept verbatim)."""
    if not findings:
        return text
    head = ["NODE MAINTENANCE (automated check):"] + ["- " + f for f, _ in findings]
    return "\n".join(head) + "\n\n--- agent note (unverified) ---\n" + text


# --- Extended-resource (device-plugin) evidence + completeness gate ----------------------
# A Pending pod whose FailedScheduling message says "Insufficient gpu.intel.com/i915" (or a
# pod failing UnexpectedAdmissionError "no healthy devices") is blocked on a device-plugin
# resource. The taint / node-affinity counts in the same message are nodes already ruled out,
# usually on purpose. 2026-11-29: the enrichment read them as a label/capacity problem and
# advised untainting a node, when the node that DID match had allocatable 0 because the
# device plugin had stopped registering with the kubelet. The decisive number is one query.
#
# kube-state-metrics sanitises every resource name to [A-Za-z0-9_] ("gpu.intel.com/i915" ->
# gpu_intel_com_i915), so an EXTENDED resource (the ones with a "/") is whatever is not a
# built-in name below.
_STD_RESOURCES = "cpu|memory|ephemeral_storage|storage|pods|hugepages_.+|attachable_volumes_.+"
# Device-plugin pods carry no common label across Intel / NVIDIA / generic plugins; match by name.
_PLUGIN_POD_RE = ".*(device-plugin|gpu-plugin).*"
# <dotted.domain>/<name>: extended resources are domain-qualified (gpu.intel.com/i915,
# nvidia.com/gpu, devic.es/coral). The dot keeps prose like "cpu/memory" or
# "permissions/access" after the word "insufficient" from reading as a resource.
_RESOURCE_NAME = r"[A-Za-z0-9][A-Za-z0-9-]*(?:\.[A-Za-z0-9-]+)+/[A-Za-z0-9._-]+"
_EXT_INSUFFICIENT = re.compile(r"(?i)insufficient\s+[`'\"*]*(%s)" % _RESOURCE_NAME)
_EXT_UNHEALTHY = re.compile(r"(?i)unhealthy devices\s+[`'\"*]*(%s)" % _RESOURCE_NAME)
_NO_HEALTHY = re.compile(r"(?i)no healthy devices")
_ALLOCATABLE = re.compile(r"(?i)allocatable|advertis")
_DEVICE_STATE = re.compile(r"(?i)allocatable|advertis|device[- ]plugin")
# Advice that moves the pod to a different node instead of fixing the blocked resource.
# A match counts only when not negated just before it ("do not untaint", "no need to relabel").
_NEGATION = re.compile(r"(?i)\b(?:not|never|no need|without|avoid|instead of|rather than)\b|n't\b")
_NODE_SHUFFLE = re.compile(
    r"(?i)\b(?:un-?taint\w*|re-?label\w*"
    r"|(?:remove|drop|delete)\s+(?:the\s+)?taints?"
    r"|(?:add|apply|set)\s+(?:the\s+)?(?:missing\s+)?(?:node\s+)?labels?"
    r"|label\s+(?:the\s+|a\s+)?(?:node|worker)s?)")


def _advises_node_shuffle(text):
    """True when the text recommends untainting / relabeling nodes (not when it says not to)."""
    return any(not _NEGATION.search(text[max(0, m.start() - 30):m.start()])
               for m in _NODE_SHUFFLE.finditer(text))


def _ksm_resource(name):
    """gpu.intel.com/i915 -> gpu_intel_com_i915 (kube-state-metrics' label form). Anything
    outside [A-Za-z0-9_] becomes '_', so a resource name lifted from model text can never
    carry PromQL metacharacters into a query."""
    return re.sub(r"[^A-Za-z0-9_]", "_", name)


def _short(node):
    return node.split(".")[0]


def _by_node(rows):
    out = {}
    for m, v in rows:
        n = m.get("node")
        if not n:
            continue
        try:
            out[n] = float(v)
        except (TypeError, ValueError):
            pass
    return out


def _plugin_pods(nodes):
    """Name-matched device-plugin pods on `nodes` -> {node: [(ns/pod, ready, restarts)]},
    or None when Prometheus cannot answer. Ready/restarts are strings ('?' when unknown)."""
    sel = 'pod=~"%s"' % _PLUGIN_POD_RE
    info = _prom_opt('max by (namespace, pod, node) (kube_pod_info{%s})' % sel)
    if info is None:
        return None
    ready = {(m.get("namespace"), m.get("pod")): v for m, v in _prom(
        'max by (namespace, pod) (kube_pod_status_ready{condition="true",%s})' % sel)}
    restarts = {(m.get("namespace"), m.get("pod")): v for m, v in _prom(
        'sum by (namespace, pod) (kube_pod_container_status_restarts_total{%s})' % sel)}
    out = {}
    for m, _ in info:
        node, key = m.get("node"), (m.get("namespace"), m.get("pod"))
        if node in nodes:
            out.setdefault(node, []).append((
                "%s/%s" % key, str(ready.get(key, "?")).split(".")[0],
                str(restarts.get(key, "?")).split(".")[0]))
    return out


def _ext_resource_evidence(resource):
    """Live state of ONE extended resource. Returns None when Prometheus cannot answer,
    else {nodes, degraded, lines, verdict}. `nodes` = every node that advertised it at any
    point in the last 7d; `degraded` = those whose allocatable is now below that 7d peak
    (0, or the series gone entirely -- kube-state-metrics drops it once the kubelet stops
    reporting the resource, so ABSENT is evidence, not a missing-data case)."""
    sel = 'resource="%s"' % _ksm_resource(resource)
    peak_rows = _prom_opt(
        'max by (node) (max_over_time(kube_node_status_allocatable{%s}[7d]))' % sel)
    cur_rows = _prom_opt('max by (node) (kube_node_status_allocatable{%s})' % sel)
    if peak_rows is None or cur_rows is None:
        return None
    peak, cur = _by_node(peak_rows), _by_node(cur_rows)
    nodes = sorted(n for n, p in peak.items() if p > 0)
    if not nodes:
        return {"nodes": [], "degraded": [], "lines": [], "verdict": (
            "no node has advertised %s in the last 7d (is its device plugin deployed, and is "
            "the resource name right?)" % resource)}
    parts, degraded = [], []
    for n in nodes:
        c = cur.get(n)
        if c is None or c < peak[n]:
            degraded.append(n)
            parts.append("%s=%s (was %d)" % (_short(n), "absent" if c is None else "%d" % c,
                                             peak[n]))
        else:
            parts.append("%s=%d" % (_short(n), c))
    lines = ["%s allocatable by node (live; 'was' = 7d peak): %s" % (resource, ", ".join(parts))]
    if degraded:
        plugin = _plugin_pods(set(degraded))
        if plugin is not None:
            for n in degraded:
                ps = plugin.get(n)
                if ps:
                    lines.extend("device-plugin pod on %s: %s ready=%s restarts=%s"
                                 % (_short(n), p, r, k) for p, r, k in ps)
                else:
                    lines.append("no device-plugin pod (name match) found on %s" % _short(n))
            lines.append(
                "(A plugin pod that is Running/Ready does NOT mean it registered with the "
                "kubelet. Registration in its logs and Preempted events on it are not "
                "visible here: check both.)")
    if degraded and len(degraded) == len(nodes):
        verdict = (
            "ROOT CAUSE (live metrics): the device plugin is not advertising %s on ANY node "
            "that advertised it within 7d, so a pod needing it cannot schedule or start "
            "whatever its labels and taints say." % resource)
    elif degraded:
        verdict = (
            "%s is missing or reduced on %d of %d nodes (%s): check the device plugin there "
            "before any label or taint change." % (
                resource, len(degraded), len(nodes), ", ".join(_short(n) for n in degraded)))
    else:
        verdict = (
            "%s allocatable is intact on all %d nodes that advertise it: not a "
            "plugin-registration fault (the devices may simply be fully allocated, or the "
            "pod's selectors exclude every such node)." % (resource, len(nodes)))
    return {"nodes": nodes, "degraded": degraded, "lines": lines, "verdict": verdict}


def _pending_ext_evidence():
    """Pre-gather: Pending pods that request an extended resource whose allocatable has
    dropped on at least one node, with the per-node numbers. '' when there are none (a
    Pending pod on a healthy resource is ordinary scheduling, not worth prompt space).
    Cluster-wide on purpose: the alert (e.g. a stalled HelmRelease) rarely names the pod."""
    try:
        rows = _prom(
            'max by (namespace, pod, resource) (kube_pod_container_resource_requests'
            '{resource!~"%s"} * on (namespace, pod) group_left () '
            '(kube_pod_status_phase{phase="Pending"} == 1))' % _STD_RESOURCES)
        by_res = {}
        for m, v in rows:
            if m.get("resource"):
                by_res.setdefault(m["resource"], []).append(
                    "%s/%s" % (m.get("namespace", "?"), m.get("pod", "?")))
        out = []
        for res in sorted(by_res)[:MAX_PREGATHER_RESOURCES]:
            ev = _ext_resource_evidence(res)
            if not ev or not ev["degraded"]:
                continue
            out.append("  Pending: %s (requests %s)" % (", ".join(sorted(by_res[res])[:3]), res))
            out.extend("  " + ln for ln in ev["lines"])
            out.append("  " + ev["verdict"])
        if not out:
            return ""
        return (
            "\n\nPending pods blocked on an extended resource (kube-state-metrics, live):\n"
            + "\n".join(out) +
            "\n(Resource names here are kube-state-metrics' form: '/' and '.' become '_'. "
            "This is the decisive signal for a FailedScheduling 'Insufficient <resource>' "
            "or an UnexpectedAdmissionError 'no healthy devices': report it, not labels or "
            "taints.)")
    except Exception as e:  # noqa: BLE001 -- pre-gather is best-effort
        log("extended-resource pre-gather failed: %r" % e)
        return ""


def _extended_resources_in(text):
    """Extended-resource names the text cites as blocking a pod, in order: from the
    scheduler's 'Insufficient <vendor.tld/name>' and the kubelet's 'unhealthy devices
    <vendor.tld/name>'. Built-ins ('Insufficient cpu/memory/pods') have no '/' and are
    never returned."""
    found = []
    for rx in (_EXT_INSUFFICIENT, _EXT_UNHEALTHY):
        for m in rx.finditer(text):
            name = m.group(1).rstrip(".-_")
            if "/" in name and name not in found:
                found.append(name)
    return found


def _mentions_allocatable(text, resource):
    """True when the text speaks of allocatable/advertising within ~240 chars of the
    resource's name (full, kube-state-metrics form, or its short tail e.g. 'i915')."""
    toks = {resource.lower(), _ksm_resource(resource).lower()}
    tail = resource.rsplit("/", 1)[-1].lower()
    if len(tail) >= 3:
        toks.add(tail)
    low = text.lower()
    for m in _ALLOCATABLE.finditer(low):
        window = low[max(0, m.start() - 240):m.end() + 240]
        if any(t in window for t in toks):
            return True
    return False


def _admission_failed_resources():
    """A bare 'no healthy devices' names no resource: recover it from the pods that failed
    UnexpectedAdmissionError (kube-state-metrics) and the extended resources they request."""
    pods = _prom('max by (namespace, pod) (kube_pod_status_reason'
                 '{reason="UnexpectedAdmissionError"} == 1)')
    names = sorted({m.get("pod", "") for m, _ in pods
                    if re.fullmatch(r"[a-z0-9][a-z0-9.-]*", m.get("pod", ""))})[:5]
    if not names:
        return []
    rows = _prom('max by (resource) (kube_pod_container_resource_requests'
                 '{resource!~"%s",pod=~"%s"})' % (_STD_RESOURCES, "|".join(names)))
    return sorted({m["resource"] for m, _ in rows if m.get("resource")})[:MAX_PREGATHER_RESOURCES]


def _ext_resource_gate_inner(text):
    named = _extended_resources_in(text)
    from_text = bool(named)
    device_fault = bool(_NO_HEALTHY.search(text))
    if not named and not device_fault:
        return text
    if not named:
        named = _admission_failed_resources()
    shuffles = _advises_node_shuffle(text)
    flagged = []          # (resource-or-None, reason, evidence-or-None)
    for res in named:
        ev = _ext_resource_evidence(res)
        checked = (_mentions_allocatable(text, res) if from_text
                   else bool(_DEVICE_STATE.search(text)))
        if not checked:
            why = ("the note cites %s as blocking a pod but never states that resource's "
                   "allocatable on the candidate nodes" % res)
        elif shuffles and ev and ev["degraded"]:
            why = ("the note advises relabeling or untainting nodes, but %s is missing or "
                   "reduced on the nodes that advertise it, so the node that matches is "
                   "itself blocked on the resource" % res)
        else:
            continue
        flagged.append((res, why, ev))
    if not named and not _DEVICE_STATE.search(text):
        flagged.append((None, "the note reports a device failure ('no healthy devices') but "
                        "never checks the device plugin or any node's allocatable", None))
    if not flagged:
        log("ext-resource gate: ok (allocatable addressed)")
        return text
    head = ["INCOMPLETE DIAGNOSIS (automated check): " + "; ".join(w for _, w, _ in flagged)
            + ". Do not relabel or untaint nodes on the strength of the note below until "
            "that resource's allocatable on the matching nodes is confirmed."]
    for res, _, ev in flagged:
        if res is None:
            continue
        if ev is None:
            head.append("Live allocatable for %s could not be read (Prometheus "
                        "unavailable): check kube_node_status_allocatable on the matching "
                        "nodes." % res)
            continue
        head.extend(ev["lines"])
        head.append(ev["verdict"])
    log("ext-resource gate: flagged %s" % ", ".join(r or "(unresolved)" for r, _, _ in flagged))
    return "\n".join(head) + "\n\n--- agent note (unverified) ---\n" + text


def _ext_resource_gate(text):
    """Send-gate: a reply that cites an extended-resource failure (Insufficient
    <vendor.tld/name>, or 'no healthy devices') without checking that resource's allocatable
    is an incomplete diagnosis -- the 2026-11-29 miss. Flag it and prepend the live per-node
    allocatable + device-plugin pod state so the email carries the decisive number. Also
    flags relabel/untaint advice while the resource is missing on the matching nodes. The
    agent's own text is kept verbatim. FAIL OPEN: any error returns the text unchanged."""
    try:
        return _ext_resource_gate_inner(text)
    except Exception as e:  # noqa: BLE001 -- a gate bug must not eat the enrichment
        log("ext-resource gate failed (%r) — enrichment passed through unchanged" % e)
        return text


def _agent_prompt(alerts):
    lines = []
    for a in alerts[:MAX_ALERTS]:
        loc = (" ns=%s" % a["namespace"]) if a["namespace"] else ""
        pod = (" pod=%s" % a["pod"]) if a["pod"] else ""
        cont = (" container=%s" % a["container"]) if a.get("container") else ""
        sev = (" [%s]" % a["severity"]) if a["severity"] else ""
        lines.append("- %s%s%s%s%s: %s" % (a["alertname"], sev, loc, pod, cont, a["text"][:200]))
    listing = "\n".join(lines)
    evidence = _pregather(alerts) + _pending_ext_evidence()
    return (
        "An AlertManager group just fired. Triage it with your read-only tools. For each "
        "alert: real signal or transient noise, the likely cause, and the single next step "
        "you would propose. Live evidence is pre-gathered below where available — use it; "
        "it already answers 'is the node healthy' for the affected pods, so don't re-query "
        "that. If one alert is squarely another domain's expertise "
        "(storage / network / ml / smart-home), you MAY delegate ONE focused deep-dive to "
        "that specialist and fold their finding in — but tell the specialist this is an "
        "unattended one-way pipeline: it must answer directly from read-only inspection and "
        "MUST NOT ask for confirmation or request any input. A specialist that stalls "
        "waiting for approval hangs this whole enrichment until it times out, so if it "
        "cannot answer without confirming an action, it should decline the deep-dive and "
        "report what it found read-only. For any OOMKilled or memory alert, your reply MUST "
        "name the workload (namespace/pod/container) and state its memory limit and recent "
        "mem_usage_peak (cgroup-enforced) from the pre-gathered evidence — never omit the "
        "identity or those numbers. An OOMKill is a per-container cgroup-limit event: compare "
        "mem_usage_peak vs limit, NOT working_set and NOT node memory. If mem_usage_peak sits "
        "at the limit while working_set_peak is far below, that is a page-cache-driven OOM "
        "under heavy file I/O — do not treat it as a contradiction to explain away, and do "
        "not answer it with a bigger limit. Before proposing a bigger memory limit, read "
        "any OOM finding lines in the evidence (RSS far below the limit, a steady climb, "
        "an image change). For a Pending pod whose FailedScheduling message "
        "says `Insufficient <vendor.tld/resource>` (any resource name containing a '/', e.g. "
        "gpu.intel.com/i915 or nvidia.com/gpu, NOT cpu or memory), or a pod failing "
        "UnexpectedAdmissionError with 'no healthy devices': the taint and node-affinity "
        "counts in that message are nodes already excluded, not the cause. First read that "
        "resource's allocatable on the nodes that DO match the pod's nodeSelector/affinity. "
        "If it is 0, absent, or below the request, check the device-plugin pod on that node "
        "(Running? logs show registration with the kubelet? recent Preempted events?) and "
        "report 'device plugin not advertising <resource>' as the root cause, quoting the "
        "allocatable you read. Never recommend untainting or relabeling a node until you have "
        "confirmed the node that already matches is not itself blocked on that resource. "
        "This is a one-way enrichment note that "
        "rides alongside the page AlertManager already sent — nobody can reply, so never ask "
        "a question. The FIRST line of your reply must be exactly VERDICT: ACTIONABLE if at "
        "least one listed alert needs a human to do something, VERDICT: TRANSIENT if it "
        "would need a human only if it does not clear on its own within minutes (a rollout "
        "or restart in progress, a pod not yet Ready, a brief blip; the bridge re-checks "
        "later and sends only if still firing), or VERDICT: NOISE if none does (already "
        "resolved, expected, or self-healing); a NOISE reply is not sent. "
        "Cover only the alerts listed under 'Firing alerts' below: never list or explain "
        "other firing alerts, never mention the Watchdog alert, and never add all-clear or "
        "'no action needed' lines. Reply in ENGLISH "
        "ONLY — every word, plain ASCII. Keep the whole reply "
        "under 1400 characters, plain text, no markdown.\n\nFiring alerts:\n" + listing + evidence
    )


def _parse_jsonrpc(raw):
    """Body may be a plain JSON-RPC object OR an SSE stream of `data: {…}` lines
    (kagent's MCP endpoint advertises text/event-stream). Return the last JSON
    object. Mirrors local-cron/app/resources/a2a_client.py's parser."""
    raw = raw.strip()
    if raw.startswith("{"):
        return json.loads(raw)
    obj = {}
    for line in raw.splitlines():
        line = line.strip()
        if line.startswith("data:"):
            chunk = line[5:].strip()
            if chunk and chunk != "[DONE]":
                try:
                    obj = json.loads(chunk)
                except Exception:  # noqa: BLE001
                    pass
    return obj


def _task_dump_text(s):
    """kagent falls back to serializing the WHOLE A2A task into the content part when
    the agent ends without a final text answer (e.g. the strong tier failed over to the
    7B model mid-run and it stopped on a tool call). Emailing that verbatim sent Rob a
    wall of function_call/function_response JSON (2026-11-21 SparkVllmDriverPodDown).
    If `s` is such a dump, return only the agent's prose text parts (status message
    first, else the last artifact carrying text); '' when there is none. Anything
    that is not an A2A task dump is returned unchanged."""
    st = (s or "").strip()
    if not st.startswith("{"):
        return s or ""
    try:
        task = json.loads(st)
    except ValueError:
        return s
    # Only an A2A Task shape counts as a dump; any other JSON object is a legitimate
    # reply (the doer accepts a bare {...} intent proposal) and passes through.
    if not isinstance(task, dict) or not ({"artifacts", "history"} & set(task)
                                          or task.get("kind") == "task"):
        return s

    def texts(parts):
        out = []
        for p in parts or []:
            if not isinstance(p, dict):
                continue
            ptype = ((p.get("metadata") or {}).get("kagent.dev/a2a/part-type") or "")
            if ptype.startswith("function_") or "data" in p:
                continue
            t = p.get("text")
            if isinstance(t, str) and t.strip():
                out.append(t.strip())
        return out

    msg = (task.get("status") or {}).get("message") or {}
    found = texts(msg.get("parts"))
    if not found:
        for art in reversed(task.get("artifacts") or []):
            found = texts((art or {}).get("parts"))
            if found:
                break
    return "\n\n".join(found)


def date_preamble(now=None):
    """Prepended to every agent prompt: the model has no clock, and without the
    date it judges cert expiry, backup age or "firing since" against a date it
    guesses from training data. Same line as local-cron's a2a_client."""
    if now is None:
        now = datetime.datetime.now(_ET) if _ET else datetime.datetime.now().astimezone()
    zone = "America/New_York" if _ET else (now.tzname() or "local time")
    return ("CURRENT DATE: today is %s %s (%s). Use this date, not one you remember, "
            "for every age, overdue, expiry or past/future judgment: a date on or "
            "before today is in the past.\n\n"
            % (now.strftime("%A"), now.strftime("%Y-%m-%d"), zone))


def _call_agent(prompt):
    body = json.dumps({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {
            "name": "invoke_agent",
            "arguments": {
                "agent": {"namespace": "ai", "name": AGENT},
                "message": date_preamble() + prompt,
                # message_id is a STICKY SESSION KEY in the kagent controller, not a
                # request id (home-ops#15934 / project_kagent_broker_handshake_stale_catalog
                # in memory) — reusing a constant here made every invocation replay the
                # first-ever cached task result ("PONG", from a connectivity smoke test)
                # instead of running fresh triage. Unique per call, mirroring the fix
                # already applied in local-cron/app/resources/a2a_client.py.
                "message_id": "alert-bridge-%s" % uuid.uuid4(),
            },
        },
    }).encode()
    req = urllib.request.Request(AGENT_URL, data=body, headers={
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    })
    with urllib.request.urlopen(req, timeout=AGENT_TIMEOUT) as r:
        resp = _parse_jsonrpc(r.read().decode())
    if resp.get("error"):
        raise RuntimeError("invoke_agent error: %r" % resp["error"])
    result = resp.get("result", {}) or {}
    sc = result.get("structuredContent") or {}
    if sc.get("text"):
        return _task_dump_text(sc["text"])
    parts = [p.get("text", "") for p in (result.get("content") or [])
             if p.get("type") == "text"]
    return _task_dump_text(parts[-1]) if parts else ""


def _notify(subject, body):
    """POST a themed HTML email through notify-mcp's /send route. No auth: notify-mcp
    holds the relay recipient-lock, so it can only ever email Rob. Non-fatal — a failed
    send is logged, never raised (the alert still paged via AlertManager separately)."""
    try:
        data = json.dumps({"subject": subject, "body": body, "agent": AGENT_NAME}).encode()
        req = urllib.request.Request(
            NOTIFY_URL, data=data, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as r:
            if r.status // 100 != 2:
                raise RuntimeError("notify-mcp HTTP %s" % r.status)
        log("enrichment emailed")
    except Exception as e:  # noqa: BLE001
        log("notify-mcp send failed: %r" % e)


def _claim(alerts, now=None):
    """Return the alerts not taken for enrichment within ENRICH_COOLDOWN, and take them.

    AlertManager re-posts a group that is still firing every repeatInterval (6h), and a
    flapping alert re-fires with a new startsAt each time. Without this, each re-post
    mailed a fresh enrichment of the same problem: 34 of 53 emails in the week to
    2026-12-30 were three Ceph alerts repeating (CephDaemonCrash every 6h while the
    crash stayed unarchived, CephOSDDownHigh flapping during the worker2 DIMM fault).
    An alert is taken when its run STARTS, not when an email goes out, so a re-post
    that lands while the first run is still going (runs take up to ~7 min) is dropped
    too, and a NOISE or cleared verdict holds for the cooldown instead of re-running the
    agent every 6h. Skipping loses only supplemental context: AlertManager paged each
    re-fire independently. In memory only: a pod restart forgets, so at worst one repeat
    email follows a restart."""
    if ENRICH_COOLDOWN <= 0:
        return alerts
    now = time.time() if now is None else now
    with _claimed_lock:
        for fp in [fp for fp, t in _claimed.items() if now - t >= ENRICH_COOLDOWN]:
            del _claimed[fp]
        fresh = [a for a in alerts if a["fingerprint"] not in _claimed]
        for a in fresh:
            _claimed[a["fingerprint"]] = now
    return fresh


def _handle(payload):
    try:
        alerts = _firing(payload)
        if not alerts:
            log("no firing alerts in group — nothing to enrich")
            return
        # Only the alerts that reach the prompt are claimed; the rest stay eligible.
        fresh = _claim(alerts[:MAX_ALERTS])
        if not fresh:
            log("[%s] already enriched within %dh — skipped (AlertManager paged "
                "independently)" % (", ".join(sorted({a["alertname"] for a in alerts}))[:120],
                                    ENRICH_COOLDOWN // 3600))
            return
        alerts = fresh
        names = ", ".join(sorted({a["alertname"] for a in alerts}))[:120]
        log("enriching group: %s (%d firing)" % (names, len(alerts)))
        try:
            text = _call_agent(_agent_prompt(alerts))
        except Exception as e:  # noqa: BLE001
            # Enrichment failed (timeout, stuck A2A delegation, agent down). Do NOT
            # email a degraded fallback: AlertManager has already paged this alert
            # independently (the route that forwards here uses continue: true), so a
            # raw-detail email carrying no enrichment is a pure duplicate of the page
            # Rob already got — the non-actionable noise the watcher rules forbid.
            # Log only; the page stands on its own.
            #
            # LOAD-BEARING ASSUMPTION: every alert routed to this bridge also pages via
            # AlertManager (continue: true on the forwarding route). If a future route
            # ever forwards here WITHOUT an independent page, suppressing here would
            # silently drop it — keep continue: true, or re-introduce a fallback.
            log("agent call failed for [%s]: %r — fallback email suppressed "
                "(AlertManager paged independently)" % (names, e))
            return
        if not text:
            log("agent returned no text for [%s]" % names)
            return
        if is_agent_run_failure(text):
            # Same handling as the exception branch above: the run produced no
            # enrichment, and AlertManager already paged. Usually a context overflow.
            log("agent run failed for [%s]: %r — enrichment suppressed "
                "(AlertManager paged independently)" % (names, text.strip()[:300]))
            return
        # English-only send-gate. If the reply drifted into CJK, re-ask ONCE with a
        # corrective preface (a fresh message_id -> fresh session), then suppress if it
        # still drifts. Suppressing loses only supplemental context, never the page —
        # AlertManager paged this alert independently (continue: true on the forwarding
        # route), the same load-bearing assumption the agent-failure branch above relies on.
        if is_non_english(text):
            log("non-English reply (CJK detected) for [%s] — re-asking once "
                "with corrective preface" % names)
            try:
                text = _call_agent(_CORRECTIVE_PREFACE + _agent_prompt(alerts))
            except Exception as e:  # noqa: BLE001
                log("re-ask failed for [%s]: %r — enrichment suppressed" % (names, e))
                return
            if not text or is_non_english(text):
                log("reply still non-English after re-ask for [%s] — enrichment "
                    "suppressed (English-only; AlertManager paged independently)" % names)
                return
        verdict, body = _split_verdict(text)
        if verdict is None:
            log("no VERDICT line from agent for [%s] — sending as-is (fail open)" % names)
        # Resolved-before-send gate. The agent call takes minutes; an alert that cleared
        # meanwhile (a slow cold start, a self-healing blip) would otherwise get an email
        # calling it "real signal" after it is already gone (2026-11-21
        # SparkVllmDriverPodDown: pod Ready 10:17:16, enrichment sent 10:18:04).
        # Settle first so the exporter scrape catches up, then re-check (_still_active).
        # Suppressing loses only supplemental context — AlertManager sends its own
        # resolved notice.
        time.sleep(RECHECK_DELAY)
        if _still_active(alerts) is False:
            log("no alert in [%s] still firing at send time — enrichment suppressed" % names)
            return
        # Extended-resource completeness gate (see _ext_resource_gate) and OOM limit-bump
        # gate (see _oom_limit_gate). Both fail open.
        gated = _oom_limit_gate(_ext_resource_gate(body), alerts)
        flagged = gated != body
        # Verdict gate (see _split_verdict). If the extended-resource gate flagged the
        # reply, the agent missed a real problem, so that outranks a NOISE verdict.
        if verdict == "noise" and not flagged:
            log("agent judged [%s] noise — enrichment suppressed (AlertManager paged "
                "independently)" % names)
            return
        # Node-maintenance check (see _maintenance_findings). It adds context, not a missed
        # problem, so it never overrides the gates above. A planned drain/reboot is held like
        # TRANSIENT whatever the verdict: it usually clears once the pod is rescheduled, and
        # the hold still sends it if the alert outlasts the wait.
        maint = _maintenance_findings(alerts)
        gated = _maintenance_note(gated, maint)
        planned = any(p for _, p in maint)
        if planned and verdict != "transient":
            log("[%s] lines up with node maintenance — holding as transient" % names)
        # Transient hold (see _defer_transient). Same precedence: a flagged reply is sent now.
        if ((verdict == "transient" or planned) and not flagged
                and _defer_transient(alerts, names, gated)):
            return
        _notify("kagent enrichment: %s" % names, gated)
        log("enrichment sent for [%s]" % names)
    finally:
        _sem.release()


def _defer_transient(alerts, names, body):
    """Hold a TRANSIENT note on a timer (_transient_followup) instead of a worker slot, so
    a long wait never blocks the next alert group. Returns False when the note can't be
    held (TRANSIENT_WAIT is 0, or MAX_TRANSIENT_PENDING are already held) and the caller
    sends it now: fail open. A held note is lost if the pod restarts; the page stands."""
    global _transient_pending
    if TRANSIENT_WAIT <= 0:
        return False
    with _transient_lock:
        if _transient_pending >= MAX_TRANSIENT_PENDING:
            log("transient hold full (%d) — sending [%s] now" % (_transient_pending, names))
            return False
        _transient_pending += 1
    t = threading.Timer(TRANSIENT_WAIT, _transient_followup, (alerts, names, body))
    t.daemon = True
    t.start()
    log("agent judged [%s] transient — re-checking in %ds before sending"
        % (names, TRANSIENT_WAIT))
    return True


def _transient_followup(alerts, names, body):
    """After the hold: suppress if no alert in the group still fires, else send with a
    note that it outlasted the wait. Unknown (_still_active None) sends: fail open."""
    global _transient_pending
    try:
        if _still_active(alerts) is False:
            log("transient [%s] cleared within %ds — enrichment suppressed"
                % (names, TRANSIENT_WAIT))
            return
        _notify("kagent enrichment: %s" % names,
                "Still firing after %d min (first judged possibly transient).\n\n%s"
                % (TRANSIENT_WAIT // 60, body))
        log("transient [%s] still firing after hold — enrichment sent" % names)
    except Exception as e:  # noqa: BLE001
        log("transient follow-up failed for [%s]: %r" % (names, e))
    finally:
        with _transient_lock:
            _transient_pending -= 1


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/healthz":
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")
            return
        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        if self.path != "/alerts":
            self.send_response(404)
            self.end_headers()
            return
        try:
            n = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(n).decode()) if n else {}
        except Exception as e:  # noqa: BLE001
            log("bad webhook body: %r" % e)
            self.send_response(400)
            self.end_headers()
            return
        # ACK immediately; process off-thread so AlertManager never times out/retries.
        if _sem.acquire(blocking=False):
            threading.Thread(target=_handle, args=(payload,), daemon=True).start()
            self.send_response(202)
        else:
            log("max inflight (%d) reached — dropping enrichment (alert still paged)" % MAX_INFLIGHT)
            self.send_response(429)
        self.end_headers()

    def log_message(self, *args):
        pass  # quiet; we log our own lines


if __name__ == "__main__":
    log("starting on :8080 -> %s (timeout %ds, max_inflight %d, pregather=%s)" % (
        AGENT_URL, AGENT_TIMEOUT, MAX_INFLIGHT, "on" if PROM_URL else "off"))
    try:
        ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
    except KeyboardInterrupt:
        sys.exit(0)
