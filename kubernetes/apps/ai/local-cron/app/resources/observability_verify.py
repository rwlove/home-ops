#!/usr/bin/env python3
"""Deterministic ground-truth backstop for the observability-triage watcher.

Opt-in (OBS_VERIFY=true, set only on cronjob-observability-triage.yaml):
before the shared triage_run.py send-gate emails a PROBLEM body, two classes of
claim the local model has gotten wrong are checked against Prometheus.

1. FLUX DEPENDENCY CASCADE. The 2026-11-21 12:02 run reported
   "FluxReconciliationFailure (critical) -- ~170 Kustomizations ... pending,
   Flux unable to reconcile. Systemic." Live truth: one Kustomization
   (rook-ceph-cluster) was Progressing through a long HelmRelease upgrade and
   every other not-ready Kustomization was `DependencyNotReady` -- a DAG wait
   behind that one root, not a failure (the FluxReconciliationFailure alert
   was only `pending`). A chunk that claims Kustomizations are failing /
   pending / not ready is REWRITTEN to one line naming the real root(s), when
   flux_resource_info shows at least one DependencyNotReady Kustomization.

2. NODE FREE-SPACE FIGURES. The same run stated "spark: 70 GB free" -- spark had
   702 GB free; 70 GB was its 2-day USAGE delta (CephNodeDiskspaceWarning is a
   predict_linear "full within 5 days" rule, not a low-space threshold). Every
   "<node>: <N> GB free" figure is checked against node_filesystem_avail_bytes
   for `/`; a figure off by more than 15% is replaced in place with the live
   value.

3. PENDING-ONLY ALERTS. The 2026-11-29 12:04 run emailed
   "etcdMemberCommunicationSlow pending" and "LokiRequestLatency pending
   critical -- p99 ~0.51s" (the rule's threshold is 1s; the figure came from
   the model's own ad-hoc histogram_quantile, not the alert). A pending alert
   has not met its `for:` -- the rule's own flap filter -- so it is not yet a
   problem. A chunk that names exactly one alertname seen in ALERTS over the
   last 6h, where that alert has NO firing series now AND (it is pending now OR
   the chunk itself calls it pending), is DROPPED.
   Per instance too: the 2026-12-21 12:18 mail carried
   "BlackboxIoTDeviceUnreachable/kodi-bedroom -- currently pending (not yet
   firing)" next to a real reolink-frontdoor finding. The alertname was firing
   (for the camera), so the name-level check kept the kodi-bedroom chunk. When
   the named alert IS firing, a chunk that calls it pending, names a label
   value (instance, device, pod ...) seen on that alert in 6h but not on any
   of its firing series now, and names none of the firing-only values, is
   DROPPED.

FAIL-SAFE DIRECTION: PROM_URL unset, Prometheus unreachable, an empty or
unparseable result, or an unmatched node/alert name -> that chunk/figure is
left UNCHANGED. Backstops 1-2 rewrite only what they have positively measured;
backstop 3 drops a chunk only when Prometheus positively shows its one named
alert is not firing.

Stdlib only -- no deps, matches the rest of this app.
"""
import json
import os
import re
import urllib.parse
import urllib.request

import longhorn_verify  # reuse its markdown chunk splitter (same discipline)

# --- 1. Flux cascade --------------------------------------------------------
_FLUX_SUBJECT = re.compile(r"(?i)(kustomizations?\b|FluxReconciliationFailure|\bflux\b)")
_FLUX_CLAIM = re.compile(
    r"(?i)(pending|not[ \t-]*ready|fail|unable to reconcile|stuck|systemic)"
)
Q_FLUX = (
    'max by (exported_namespace, name, reason) '
    '(flux_resource_info{kind="Kustomization",ready!="True",suspended="False"})'
)

# --- 2. Free-space figures ---------------------------------------------------
# `worker8`: 132 GB free  |  spark : 70 GB free (ext4, /)  |  **worker8** 132GB free
_FREE_FIG = re.compile(
    r"(?P<node>[A-Za-z][\w.-]*)(?P<sep>[`*]*[ \t]*:?[ \t]*)"
    r"(?P<num>\d+(?:\.\d+)?)(?P<unit>[ \t]*GB)(?P<tail>[ \t]+free)"
)
Q_FREE = 'node_filesystem_avail_bytes{mountpoint="/",fstype!~"tmpfs|overlay"}'
FREE_TOLERANCE = 0.15


def _query(prom_url, expr, timeout=10):
    """Instant query -> list of (metric-labels, float) (empty list = empty vector)."""
    url = prom_url + "/api/v1/query?query=" + urllib.parse.quote(expr)
    with urllib.request.urlopen(url, timeout=timeout) as r:
        data = json.loads(r.read().decode("utf-8", "replace"))
    if data.get("status") != "success":
        raise ValueError("prometheus status=%r" % data.get("status"))
    return [(s["metric"], float(s["value"][1])) for s in data["data"]["result"]]


def is_flux_cascade_claim(chunk):
    return bool(_FLUX_SUBJECT.search(chunk) and _FLUX_CLAIM.search(chunk))


def flux_cascade_line(rows):
    """Build the replacement line from flux_resource_info rows, or None when the
    live state is NOT a dependency cascade (no DependencyNotReady waiters)."""
    waiting = [m for m, _ in rows if m.get("reason") == "DependencyNotReady"]
    roots = sorted(
        "%s/%s (%s)" % (m.get("exported_namespace", "?"), m.get("name", "?"),
                        m.get("reason", "?"))
        for m, _ in rows if m.get("reason") != "DependencyNotReady"
    )
    if not waiting:
        return None
    if roots:
        return ("PROBLEM: Flux -- %d Kustomization(s) are waiting on dependencies "
                "(a DAG cascade, not failures); the root(s) not ready: %s. Next "
                "step: fix the root; the waiters reconcile on their own."
                % (len(waiting), ", ".join(roots[:5])))
    return ("PROBLEM: Flux -- %d Kustomization(s) report DependencyNotReady with "
            "no non-dependency root not ready (a reconcile wave mid-walk). Next "
            "step: re-check in 15m before acting." % len(waiting))


def rewrite_flux_cascade(body, log=None, query=None):
    chunks = longhorn_verify._split_chunks(body)
    claims = [c for c in chunks if is_flux_cascade_claim(c)]
    if not claims:
        return body
    rows = query(Q_FLUX)
    line = flux_cascade_line(rows)
    if line is None:
        if log:
            log("obs-verify: flux claim kept -- no DependencyNotReady waiters live")
        return body
    out, emitted = [], False
    for c in chunks:
        if is_flux_cascade_claim(c):
            if not emitted:
                out.append(line)
                emitted = True
            continue
        out.append(c)
    if log:
        log("obs-verify: rewrote %d flux claim chunk(s) -> %s" % (len(claims), line))
    return "\n\n".join(out).rstrip()


def _match_node(token, free_by_node):
    """Map a model-written node token (short or FQDN) to exactly one live node."""
    t = token.lower().strip("`*")
    hits = [n for n in free_by_node if n.lower() == t or n.lower().split(".")[0] == t]
    return hits[0] if len(hits) == 1 else None


def correct_free_figures(body, log=None, query=None):
    if not _FREE_FIG.search(body):
        return body
    free_by_node = {}
    for m, v in query(Q_FREE):
        node = m.get("nodename") or m.get("instance", "").split(":")[0]
        if node:
            free_by_node[node] = v / 1e9
    if not free_by_node:
        return body

    def fix(mo):
        node = _match_node(mo.group("node"), free_by_node)
        if node is None:
            return mo.group(0)
        stated, actual = float(mo.group("num")), free_by_node[node]
        if actual > 0 and abs(stated - actual) / actual <= FREE_TOLERANCE:
            return mo.group(0)
        if log:
            log("obs-verify: %s free-space figure %.0f GB -> live %.0f GB"
                % (node, stated, actual))
        return "%s%s%.0f%s%s" % (mo.group("node"), mo.group("sep"), actual,
                                 mo.group("unit"), mo.group("tail"))

    return _FREE_FIG.sub(fix, body)


# --- 3. Pending-only alerts --------------------------------------------------
# Alphanumeric runs, so "_" separates: the 2026-12-20 06:18 mail wrote
# "NodeDiskIOSaturation_pending_dm-10", which a \b-bounded token read as one
# unknown word, leaving the chunk with no named alert.
_ALERT_TOKEN = re.compile(r"(?<![A-Za-z0-9])[A-Za-z][A-Za-z0-9]{5,}(?![A-Za-z0-9])")
_PENDING_WORD = re.compile(r"(?i)\bpending\b")
# Full series, not `count by (alertname)`: the per-instance check needs labels.
Q_ALERTS_SEEN = "max_over_time(ALERTS[6h])"
Q_ALERTS_NOW = "ALERTS"
# Labels that never tell two series of one alert apart (or that every chunk
# mentions anyway); the rest -- instance, device, pod, ... -- identify a series.
_NON_IDENTIFYING = {"__name__", "alertname", "alertstate", "severity",
                    "namespace", "job", "prometheus"}


def _ident_values(metric):
    """A series' identifying label values. Short or numeric values are skipped:
    they match chunk text by accident."""
    return {v for k, v in metric.items()
            if k not in _NON_IDENTIFYING and len(v) >= 3 and not v.isdigit()}


def _mentions(chunk, value):
    return re.search(r"(?<![A-Za-z0-9])" + re.escape(value) + r"(?![A-Za-z0-9])",
                     chunk) is not None


def _pending_instance_chunk(chunk, firing_vals, other_vals):
    """True when a chunk about a FIRING alert is really about one of its
    non-firing series: it says pending, names a value only non-firing series
    carry, and names none that only firing series carry."""
    if not _PENDING_WORD.search(chunk):
        return False
    firing_only = firing_vals - other_vals
    other_only = other_vals - firing_vals
    return (any(_mentions(chunk, v) for v in other_only)
            and not any(_mentions(chunk, v) for v in firing_only))


def _series_key(metric):
    """One alert series regardless of state: pending and firing share it."""
    return frozenset((k, v) for k, v in metric.items() if k != "alertstate")


def drop_pending_only(body, log=None, query=None):
    seen_rows = [m for m, _ in query(Q_ALERTS_SEEN) if m.get("alertname")]
    seen = {m["alertname"] for m in seen_rows}
    if not seen:
        return body
    now_rows = [m for m, _ in query(Q_ALERTS_NOW) if m.get("alertname")]
    firing, pending, firing_vals = set(), set(), {}
    firing_keys = set()
    for m in now_rows:
        name = m["alertname"]
        if m.get("alertstate") == "firing":
            firing.add(name)
            firing_keys.add(_series_key(m))
            firing_vals.setdefault(name, set()).update(_ident_values(m))
        else:
            pending.add(name)
    # Values of the series that are NOT firing now: pending now, or seen in 6h
    # and since resolved.
    other_vals = {}
    for m in seen_rows + now_rows:
        if _series_key(m) not in firing_keys:
            other_vals.setdefault(m["alertname"], set()).update(_ident_values(m))
    chunks = longhorn_verify._split_chunks(body)
    kept, dropped = [], []
    for c in chunks:
        named = {t for t in _ALERT_TOKEN.findall(c) if t in seen}
        if len(named) == 1:
            name = next(iter(named))
            if name not in firing and (name in pending or _PENDING_WORD.search(c)):
                dropped.append(name)
                continue
            if name in firing and _pending_instance_chunk(
                    c, firing_vals.get(name, set()), other_vals.get(name, set())):
                dropped.append(name + " (non-firing instance)")
                continue
        kept.append(c)
    if not dropped:
        return body
    if log:
        log("obs-verify: dropped %d pending-only alert chunk(s) (%s)"
            % (len(dropped), ", ".join(dropped)))
    out = "\n\n".join(kept).rstrip()
    # The leading PROBLEM: tag usually sits on the first finding's line; if that
    # chunk was dropped, re-prefix so the body still reads as a report.
    if out and not out.lstrip().upper().startswith("PROBLEM"):
        out = "PROBLEM: " + out.lstrip()
    return out


def verify(body, log=None, query=None):
    """Apply all three backstops. On ANY failure the body is returned UNCHANGED."""
    try:
        prom_url = os.environ.get("PROM_URL", "").rstrip("/")
        if not prom_url and query is None:
            return body
        q = query or (lambda expr: _query(prom_url, expr))
        body = rewrite_flux_cascade(body, log=log, query=q)
        body = correct_free_figures(body, log=log, query=q)
        return drop_pending_only(body, log=log, query=q)
    except Exception as e:  # noqa: BLE001 -- a verify failure must not bury a finding
        if log:
            log("obs-verify: failed (%s) -- passing body through unchanged" % e)
        return body
