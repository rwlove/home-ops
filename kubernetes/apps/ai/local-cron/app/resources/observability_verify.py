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
alert is not firing. Backstop 4 (memory-limit bumps, see annotate_limit_bumps)
only APPENDS a note, and only when it has measured the contrary evidence.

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


# --- 4. Memory-limit bumps the evidence contradicts ---------------------------
# The 2026-12-27 12:17 run said "storage/garage-replica: 4 OOMKilled/Error runs ...
# Proposed fix: inspect the current resources.limits.memory on the garage-replica
# CronJob, bump it by ~50%". Live truth: rclone's RSS peaked at ~200Mi of its 2Gi limit
# while cgroup usage sat at 2Gi -- NFS page cache filled the cgroup during the storage
# host's RAID check, so a bigger limit holds more cache (#17684). A chunk that advises a
# bigger memory limit for a <namespace>/<workload> gets an automated note APPENDED when
# that workload's containers show the limit is not the problem: RSS far below the limit
# while usage reached it (cache), or an image change in the last 7d. The chunk itself is
# kept. Mirrors alert-agent-bridge's _oom_limit_gate (shared contract, not shared code).
_SAME_SENTENCE = r"(?:[^.\n]|\.(?=\w))"   # a dot ends the sentence unless a word follows
_BUMP_VERB = r"\b(?:bump\w*|rais\w*|increas\w*|doubl\w*|grow\w*)\b"
_MEM_LIMIT = (r"(?:\b(?:memory|mem)\b" + _SAME_SENTENCE +
              r"{0,40}?\b(?:limits?|ceiling|requests?)\b|\blimits\.memory\b)")
_LIMIT_BUMP = re.compile(
    r"(?i)" + _BUMP_VERB + _SAME_SENTENCE + r"{0,80}?" + _MEM_LIMIT +
    r"|" + _MEM_LIMIT + _SAME_SENTENCE + r"{0,80}?" + _BUMP_VERB +
    r"|\b\d+\s*Mi\s*(?:->|→|to)\s*~?\d+\s*[MG]i\b")
_LIMIT_NEGATION = re.compile(
    r"(?i)\b(?:not|never|no need|without|avoid|instead of|rather than)\b|n't\b")
_WORKLOAD_REF = re.compile(r"(?<![\w/.-])([a-z0-9][a-z0-9-]{0,62})/([a-z0-9][a-z0-9-]{1,62})"
                           r"(?![\w/-])")
CACHE_RSS_RATIO = 0.5      # rss peak below this share of the limit...
CACHE_USAGE_RATIO = 0.9    # ...while cgroup usage reached this share: cache filled it
MIB = 1048576.0


def advises_limit_bump(chunk):
    """True when the chunk recommends a bigger memory limit (not when it says not to)."""
    for m in _LIMIT_BUMP.finditer(chunk):
        if not _LIMIT_NEGATION.search(chunk[max(0, m.start() - 40):m.start()]):
            return True
    return False


def _short_image(spec):
    return spec.split("@")[0].rsplit("/", 1)[-1]


def limit_findings(ns, workload, query):
    """Evidence lines that a bigger limit would not fix <ns>/<workload>'s OOMs, from its
    pods in the last 24h (7d for images). [] when the numbers look like undersizing."""
    sel = 'namespace="%s",pod=~"%s-.*"' % (ns, workload)
    limits = {m.get("container"): v for m, v in query(
        'max by (container) (max_over_time(kube_pod_container_resource_limits'
        '{%s,resource="memory"}[24h]))' % sel) if m.get("container") and v > 0}
    if not limits:
        return []
    rss = {m.get("container"): v for m, v in query(
        'max by (container) (max_over_time(container_memory_rss{%s}[24h]))' % sel)}
    usage = {m.get("container"): v for m, v in query(
        'max by (container) (max_over_time(container_memory_usage_bytes{%s}[24h]))' % sel)}
    out = []
    for c, lim in sorted(limits.items()):
        r, u = rss.get(c), usage.get(c)
        if r is not None and u is not None and r < CACHE_RSS_RATIO * lim \
                and u >= CACHE_USAGE_RATIO * lim:
            out.append("%s/%s %s: RSS peaked at %dMi (%d%% of the %dMi limit) while cgroup "
                       "usage reached %dMi in 24h, so page cache filled it and a bigger limit "
                       "holds more cache. Look at the write path (a slow NFS or disk target)"
                       % (ns, workload, c, round(r / MIB), round(100 * r / lim),
                          round(lim / MIB), round(u / MIB)))
    seen = {m.get("image_spec") for m, _ in query(
        'max by (image_spec) (max_over_time(kube_pod_container_info{%s}[7d]))' % sel)}
    live = {m.get("image_spec") for m, _ in query(
        'max by (image_spec) (kube_pod_container_info{%s})' % sel)}
    seen.discard(None)
    live.discard(None)
    old = sorted(seen - live)
    if old and len(live) == 1:
        out.append("%s/%s: image changed in the last 7d (%s -> %s); check whether the OOMs "
                   "started with it before resizing" % (
                       ns, workload, ", ".join(_short_image(i) for i in old),
                       _short_image(next(iter(live)))))
    return out


def annotate_limit_bumps(body, log=None, query=None):
    chunks = longhorn_verify._split_chunks(body)
    if not any(advises_limit_bump(c) for c in chunks):
        return body
    out, flagged = [], 0
    for c in chunks:
        notes = []
        if advises_limit_bump(c):
            for ns, wl in dict.fromkeys(_WORKLOAD_REF.findall(c)):
                notes.extend(limit_findings(ns, wl, query))
        if notes:
            flagged += 1
            c = c.rstrip() + "\n  [automated check: LIMIT BUMP UNLIKELY TO FIX -- " + \
                "; ".join(notes) + ".]"
        out.append(c)
    if not flagged:
        if log:
            log("obs-verify: limit-bump advice kept -- no contrary evidence")
        return body
    if log:
        log("obs-verify: annotated %d limit-bump chunk(s)" % flagged)
    return "\n\n".join(out).rstrip()


def verify(body, log=None, query=None):
    """Apply all four backstops. On ANY failure the body is returned UNCHANGED."""
    try:
        prom_url = os.environ.get("PROM_URL", "").rstrip("/")
        if not prom_url and query is None:
            return body
        q = query or (lambda expr: _query(prom_url, expr))
        body = rewrite_flux_cascade(body, log=log, query=q)
        body = correct_free_figures(body, log=log, query=q)
        body = drop_pending_only(body, log=log, query=q)
        return annotate_limit_bumps(body, log=log, query=q)
    except Exception as e:  # noqa: BLE001 -- a verify failure must not bury a finding
        if log:
            log("obs-verify: failed (%s) -- passing body through unchanged" % e)
        return body
