#!/usr/bin/env python3
"""Continuous NetBox-freshness sweep — Loop B, deterministic detector (Phase 1).

NetBox is an OBSERVER/MIRROR of the live network. This sweep pulls live reality
and diffs it against what NetBox records, then emails Rob ONLY when the drift
picture CHANGES. It never writes anything — Phase 1 is detect-only, zero tokens,
zero NetBox/Omada mutations. (Loop A write-back is Phase 3; gated auto-write is
Phase 4, and ships OFF.)

Design points honored here:
- Reads go through the per-backend READ-ONLY MCP services (netbox-mcp, omada-mcp),
  never the mcp-gateway broker. Credentials stay in those services; this job holds
  none.
- Deterministic collectors + differ (this file) = zero LLM tokens, so the sweep
  can run DAILY cheaply. The LLM/kagent residual (classify unknowns, compose
  narrative) is Phase 4 and gated.
- State-change-aware: a drift that is already known stays SILENT on later runs
  (feedback_alert_only_on_sustained_not_transient +
  feedback_digest_suppress_known_acknowledged_not_only_state_changes). We email
  only NEW drift and RESOLVED drift, and an ack-list (Git-editable ConfigMap)
  suppresses planned/known fingerprints entirely.

Phase 1 comparators (the Omada <-> NetBox DCIM/IPAM core the LLM monolith covered,
now deterministic): VLANs, prefixes, and network infra devices (one-directional).
Phase 2 ADDS collectors (dhcpd reservations/leases, Cilium LB pools, k8s nodes,
DNS names); client/reservation IP reconciliation is deferred to Phase 2 where the
authoritative reservation source (brain dhcpd) is available — comparing against
ephemeral Omada clients alone is noise.

Exit 0 on a clean run (emailed or silent); non-zero only on an internal failure
(so KubeJobFailed surfaces a genuinely broken sweep, not an all-clear).

Stdlib only.
"""
import datetime
import hashlib
import ipaddress
import json
import os
import sys
import urllib.request

import mcp_http


def _norm_cidr(cidr):
    """Normalize a CIDR to its network address (strip host bits) before string
    comparison. Omada's reported VLAN subnet sometimes carries a literal host
    IP with the prefix length (e.g. "192.168.1.3/16") rather than the network
    address ("192.168.0.0/16") — same network, never equal as strings."""
    if not cidr:
        return cidr
    try:
        return str(ipaddress.ip_network(cidr, strict=False))
    except ValueError:
        return cidr

# ----------------------------------------------------------------------------
# Config (env with safe defaults). Tool names/args live here so a correction is
# a Git/ConfigMap edit, not an image rebuild.
# ----------------------------------------------------------------------------
STATE_DIR = os.environ.get("STATE_DIR", "/state")
ACKED_FILE = os.environ.get("ACKED_FILE", "/config/acked.txt")
MCP_CONFIG = os.environ.get("MCP_CONFIG", "/config/mcp.json")
NOTIFY_URL = os.environ.get("NOTIFY_URL", "http://notify-mcp.mcp-system:8060/send")
AGENT = os.environ.get("AGENT", "network-operator")
COMPARE_DEVICES = os.environ.get("COMPARE_DEVICES", "true").lower() == "true"
# Phase 2 collectors (default off so a Phase-1-shaped run still works standalone;
# the CronJob sets them true). github = dhcpd/DNS from the config repo; k8s =
# nodes + LB Service IPs + Cilium LB pools via the scoped ServiceAccount.
ENABLE_GITHUB = os.environ.get("ENABLE_GITHUB", "false").lower() == "true"
ENABLE_K8S = os.environ.get("ENABLE_K8S", "false").lower() == "true"
# Max drift items rendered per digest (full detail always goes to the logs).
DIGEST_ITEM_CAP = int(os.environ.get("DIGEST_ITEM_CAP", "30"))
# Hard guard: Phase 1/2/3 are detect-only. Phase 4 flips this via a dedicated,
# separately-scoped path — NOT this env — so there is no accidental write here.
WRITE_ENABLED = False

SEEN_PATH = os.path.join(STATE_DIR, "seen.json")
# source-unreadable fingerprints that failed on the previous sweep (two-strike gate).
PENDING_PATH = os.path.join(STATE_DIR, "unreadable_pending.json")
RESULT = {"emailed": False, "new": 0, "resolved": 0, "active": 0, "sources_failed": 0,
          "held_first_strike": 0}


def log(m):
    print(m, flush=True)


# ----------------------------------------------------------------------------
# Small shape helpers — the backends wrap their payloads inconsistently.
# ----------------------------------------------------------------------------
def as_list(obj, *keys):
    """Dig a list out of a wrapped response (…{'result':{'data':[…]}} etc.)."""
    if isinstance(obj, list):
        return obj
    if isinstance(obj, dict):
        for k in keys + ("results", "data", "result", "list", "items"):
            v = obj.get(k)
            if isinstance(v, list):
                return v
            if isinstance(v, dict):
                nested = as_list(v, *keys)
                if nested:
                    return nested
    return []


def pick(d, *keys, default=None):
    for k in keys:
        if isinstance(d, dict) and d.get(k) not in (None, ""):
            return d[k]
    return default


def fp(category, key):
    """Stable 12-char fingerprint for a drift item (category + its identity)."""
    h = hashlib.sha1(("%s|%s" % (category, key)).encode()).hexdigest()
    return h[:12]


class Drift:
    __slots__ = ("fingerprint", "category", "key", "reality", "record",
                 "proposal", "target")

    def __init__(self, category, key, reality, record, proposal, target=None):
        self.fingerprint = fp(category, key)
        self.category = category
        self.key = key
        self.reality = reality
        self.record = record
        self.proposal = proposal
        # Structured, writable fields for the Phase 4 gated upsert (None = not
        # auto-writable; such drift stays detect-only / human). Only the narrow
        # SAFE categories populate this.
        self.target = target


# ----------------------------------------------------------------------------
# Collectors — every one is wrapped so a dead source becomes a FINDING, not a
# crash (an unreadable record is itself drift-worthy, reported once on change).
# ----------------------------------------------------------------------------
def collect_omada_networks(omada):
    out = []
    data = omada.call("getLanNetworkListV2")
    for n in as_list(data, "networkList"):
        vid = pick(n, "vlan", "vlanId", "vid")
        name = pick(n, "name", "networkName")
        subnet = pick(n, "subnet", "gatewaySubnet", "ipSubnet", "gateway")
        if vid is None and name is None:
            continue
        out.append({"vid": _int(vid), "name": name, "subnet": _norm_subnet(subnet)})
    return out


def collect_omada_devices(omada):
    out = []
    data = omada.call("getAllDeviceBySite")
    for d in as_list(data, "deviceList"):
        out.append({
            "name": pick(d, "name", "showName"),
            "mac": _norm_mac(pick(d, "mac", "macAddress")),
            "type": pick(d, "type", "deviceType"),
        })
    return out


def netbox_get_all(netbox, object_type, fields=None):
    """Fetch every object of `object_type`, handling pagination correctly.

    `netbox_get_objects`'s `limit`/`offset` are TOP-LEVEL tool arguments (default
    limit=5, max=100) — NOT entries inside `filters` (that dict is for NetBox API
    query filters like `name__ic`, and silently ignores an unknown `limit` key).
    Passing `{"filters": {"limit": 500}}` therefore always falls back to the
    tool's default limit of 5, regardless of the number requested — every prior
    `collect_netbox_*` call in this module did exactly that, so each one silently
    saw only the first 5 objects of its type. See home-ops PR fixing the 5
    network-drift read-path bugs (pagination, github-mcp content-block type,
    dns_name bare-vs-FQDN, LB-pool CIDR host-bit, VLAN->prefix collapse).
    """
    out = []
    offset = 0
    while True:
        args = {"object_type": object_type, "filters": {}, "limit": 100, "offset": offset}
        if fields:
            args["fields"] = fields
        data = netbox.call("netbox_get_objects", args)
        page = as_list(data)
        out.extend(page)
        nxt = data.get("next") if isinstance(data, dict) else None
        if not nxt or not page:
            break
        offset += 100
    return out


def collect_netbox_vlans(netbox):
    out = []
    for v in netbox_get_all(netbox, "ipam.vlan"):
        out.append({"vid": _int(pick(v, "vid")), "name": pick(v, "name")})
    return out


def collect_netbox_prefixes(netbox):
    out = []
    for p in netbox_get_all(netbox, "ipam.prefix"):
        vlan = p.get("vlan") if isinstance(p, dict) else None
        vid = _int(pick(vlan, "vid")) if isinstance(vlan, dict) else None
        out.append({"prefix": _norm_subnet(pick(p, "prefix")),
                    "vid": vid, "description": pick(p, "description")})
    return out


def collect_netbox_devices(netbox):
    out = []
    for d in netbox_get_all(netbox, "dcim.device"):
        out.append({"name": pick(d, "name")})
    return out


def collect_netbox_ips(netbox):
    # Flat ip-addresses (client-appliance convention) — consumed by the Phase 2
    # dhcpd / DNS / k8s / LB comparators.
    out = []
    for p in netbox_get_all(netbox, "ipam.ipaddress"):
        out.append({"address": pick(p, "address"),
                    "dns_name": pick(p, "dns_name"),
                    "description": pick(p, "description")})
    return out


def _int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _norm_mac(m):
    if not m:
        return None
    return "".join(c for c in str(m).lower() if c in "0123456789abcdef")


def _norm_subnet(s):
    if not s:
        return None
    return str(s).strip().lower()


def _bare_ip(a):
    if not a:
        return None
    return str(a).split("/")[0].strip().lower()


def _norm_name(n):
    if not n:
        return None
    return str(n).strip().lower()


# ----------------------------------------------------------------------------
# Comparators — produce Drift objects. Conservative by design (favour silence
# over noise); every proposal is marked HUMAN-ONLY (Phase 1 writes nothing).
# ----------------------------------------------------------------------------
def compare_vlans(omada_nets, nb_vlans):
    drifts = []
    nb_by_vid = {v["vid"]: v for v in nb_vlans if v["vid"] is not None}
    for n in omada_nets:
        vid = n["vid"]
        if vid is None:
            continue
        nb = nb_by_vid.get(vid)
        if nb is None:
            drifts.append(Drift(
                "vlan-missing-in-netbox", "vid=%s" % vid,
                reality="VLAN %s '%s' is live in Omada" % (vid, n["name"]),
                record="no VLAN with vid=%s in NetBox" % vid,
                proposal="HUMAN-ONLY: add VLAN vid=%s name='%s' to NetBox"
                         % (vid, n["name"])))
        elif _norm_name(nb["name"]) != _norm_name(n["name"]):
            drifts.append(Drift(
                "vlan-name-mismatch", "vid=%s" % vid,
                reality="Omada names VLAN %s '%s'" % (vid, n["name"]),
                record="NetBox names it '%s'" % nb["name"],
                proposal="HUMAN-ONLY: rename NetBox VLAN vid=%s to '%s' (or correct "
                         "Omada if NetBox is right)" % (vid, n["name"])))
    return drifts


def compare_prefixes(omada_nets, nb_prefixes):
    drifts = []
    nb_subnets = {_norm_cidr(p["prefix"]) for p in nb_prefixes if p["prefix"]}
    # A VLAN can legitimately back MULTIPLE NetBox prefixes (this network's
    # VLAN 1 maps to a supernet plus several role-based sub-prefixes) — collect
    # every prefix per vid, not just the last one a naive {vid: prefix} dict
    # comprehension would silently keep.
    nb_by_vid = {}
    for p in nb_prefixes:
        if p["vid"] is not None:
            nb_by_vid.setdefault(p["vid"], []).append(p)
    for n in omada_nets:
        sub = n["subnet"]
        if not sub:
            continue
        if _norm_cidr(sub) not in nb_subnets:
            byvid = nb_by_vid.get(n["vid"]) or []
            # Only a real mismatch if NONE of this vid's NetBox prefixes match
            # (normalized) — if the vid has prefixes but this specific subnet
            # genuinely isn't among them, flag against the first for context.
            if byvid and not any(_norm_cidr(p["prefix"]) == _norm_cidr(sub) for p in byvid):
                drifts.append(Drift(
                    "prefix-mismatch", "vid=%s" % n["vid"],
                    reality="Omada VLAN %s subnet %s" % (n["vid"], sub),
                    record="NetBox prefix(es) for vid=%s: %s"
                           % (n["vid"], ", ".join(p["prefix"] for p in byvid if p["prefix"])),
                    proposal="HUMAN-ONLY: reconcile NetBox prefix for vid=%s to %s"
                             % (n["vid"], sub)))
            elif not byvid:
                drifts.append(Drift(
                    "prefix-missing-in-netbox", "subnet=%s" % sub,
                    reality="Omada VLAN %s uses subnet %s" % (n["vid"], sub),
                    record="no matching prefix in NetBox",
                    proposal="HUMAN-ONLY: add prefix %s (vlan vid=%s) to NetBox"
                             % (sub, n["vid"])))
    return drifts


def compare_devices(omada_devices, nb_devices):
    # One-directional: live Omada infra device absent from NetBox. The reverse
    # (NetBox device decommissioned-but-still-listed) needs an "Omada-managed"
    # marker to avoid flagging the many non-Omada NetBox devices (nodes/servers);
    # that lands with Phase 4 ownership tagging.
    drifts = []
    nb_names = {_norm_name(d["name"]) for d in nb_devices if d["name"]}
    for d in omada_devices:
        nm = _norm_name(d["name"])
        if nm and nm not in nb_names:
            drifts.append(Drift(
                "device-missing-in-netbox", "name=%s" % nm,
                reality="Omada manages device '%s' (%s, mac %s)"
                        % (d["name"], d["type"], d["mac"]),
                record="no device named '%s' in NetBox" % d["name"],
                proposal="HUMAN-ONLY: add device '%s' to NetBox DCIM" % d["name"]))
    return drifts


# ----------------------------------------------------------------------------
# State-change gate + ack-list + digest
# ----------------------------------------------------------------------------
def load_acked():
    acked = set()
    try:
        with open(ACKED_FILE, encoding="utf-8") as f:
            for line in f:
                line = line.split("#", 1)[0].strip()
                if line:
                    acked.add(line)
    except FileNotFoundError:
        pass
    return acked


def load_seen():
    try:
        with open(SEEN_PATH, encoding="utf-8") as f:
            return set(json.load(f))
    except (FileNotFoundError, ValueError):
        return set()


def save_seen(fingerprints):
    os.makedirs(STATE_DIR, exist_ok=True)
    tmp = SEEN_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(sorted(fingerprints), f)
    os.replace(tmp, SEEN_PATH)


def build_digest(day, new_drifts, active_total):
    # Problems-only digest: only NEW, actionable drift is emailed. Resolved items
    # (a drift that fixed itself) are an all-clear roster — logged, never mailed.
    lines = ["FYI: NetBox-freshness sweep found NEW network drift "
             "(%s). NetBox mirrors live reality; every fix below is **human-only** "
             "(this sweep writes nothing)." % day, ""]
    shown = sorted(new_drifts, key=lambda d: (d.category, d.key))[:DIGEST_ITEM_CAP]
    lines.append("## New drift (%d)" % len(new_drifts))
    for d in shown:
        lines.append("- **%s** `%s` (`%s`)" % (d.category, d.key, d.fingerprint))
        lines.append("  - reality: %s" % d.reality)
        lines.append("  - record: %s" % d.record)
        lines.append("  - %s" % d.proposal)
    if len(new_drifts) > len(shown):
        lines.append("- _…and %d more (full list in the job logs)._"
                     % (len(new_drifts) - len(shown)))
    lines.append("")
    lines.append("_%d drift item(s) currently active. To silence a known/planned "
                 "item, add its `fingerprint` to `acked.txt` in the "
                 "network-drift app._" % active_total)
    body = "\n".join(lines)
    return body[:3500]


def notify(subject, body):
    data = json.dumps({"subject": subject, "body": body, "agent": AGENT}).encode()
    req = urllib.request.Request(
        NOTIFY_URL, data=data, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        log("digest emailed (HTTP %s)" % r.getcode())


# ----------------------------------------------------------------------------
# Main
# ----------------------------------------------------------------------------
def endpoints():
    with open(MCP_CONFIG, encoding="utf-8") as f:
        cfg = json.load(f)
    servers = cfg.get("mcpServers", {})
    return {k: v["url"] for k, v in servers.items() if "url" in v}


def compute_drifts(eps):
    """Collect every source and run every comparator. Returns (drifts,
    source_findings). Pure read — no notify, no state, no writes. Shared by the
    detector (main) and the Phase 4 gated upsert (autowrite), so both see the
    exact same drift set."""
    drifts = []
    source_findings = []

    # --- Omada (live reality) ---
    omada_nets, omada_devices = [], []
    try:
        omada = mcp_http.MCPClient("omada", eps["omada"]).connect()
        omada_nets = collect_omada_networks(omada)
        omada_devices = collect_omada_devices(omada)
        log("omada: %d networks, %d devices" % (len(omada_nets), len(omada_devices)))
    except (mcp_http.MCPError, KeyError, Exception) as e:  # noqa: BLE001
        source_findings.append(("omada", str(e)))
        log("omada source FAILED: %s" % e)

    # --- NetBox (record) ---
    nb_vlans, nb_prefixes, nb_devices, nb_ips = [], [], [], []
    try:
        netbox = mcp_http.MCPClient("netbox", eps["netbox"]).connect()
        nb_vlans = collect_netbox_vlans(netbox)
        nb_prefixes = collect_netbox_prefixes(netbox)
        nb_devices = collect_netbox_devices(netbox)
        if ENABLE_GITHUB or ENABLE_K8S:
            nb_ips = collect_netbox_ips(netbox)
        log("netbox: %d vlans, %d prefixes, %d devices, %d ips"
            % (len(nb_vlans), len(nb_prefixes), len(nb_devices), len(nb_ips)))
    except (mcp_http.MCPError, KeyError, Exception) as e:  # noqa: BLE001
        source_findings.append(("netbox", str(e)))
        log("netbox source FAILED: %s" % e)

    omada_ok = not any(n == "omada" for n, _ in source_findings)
    netbox_ok = not any(n == "netbox" for n, _ in source_findings)

    # Phase 1 comparators (Omada <-> NetBox DCIM/IPAM core).
    if omada_ok and netbox_ok:
        drifts += compare_vlans(omada_nets, nb_vlans)
        drifts += compare_prefixes(omada_nets, nb_prefixes)
        if COMPARE_DEVICES:
            drifts += compare_devices(omada_devices, nb_devices)

    # Phase 2 collectors (dhcpd/DNS from the config repo; k8s nodes + LB). They
    # need the NetBox record, so skip them if NetBox was unreadable.
    if ENABLE_GITHUB and netbox_ok:
        import gh_sources
        d, f = gh_sources.run(eps, nb_ips, nb_prefixes)
        drifts += d
        source_findings += f
    if ENABLE_K8S and netbox_ok:
        import k8s_api
        d, f = k8s_api.run(nb_ips, nb_prefixes, nb_devices)
        drifts += d
        source_findings += f

    # A source we could NOT read is itself drift (reported once on change). This
    # runs AFTER every collector so Phase 2 findings are included; comparators
    # that depend on a failed source simply contributed nothing above, so a
    # half-read sweep never emits phantom "missing in NetBox" items.
    for name, err in source_findings:
        drifts.append(Drift(
            "source-unreadable", "source=%s" % name,
            reality="live read of '%s' failed" % name,
            record="n/a",
            proposal="HUMAN-ONLY: check the %s read path (%s); detail: %s"
                     % (name, _read_path(name), err[:160])))
    return drifts, source_findings


def _read_path(source):
    """Where a source is read from, so an unreadable-source proposal points at
    the right layer. The k8s collectors call the kube-apiserver directly with
    the job's ServiceAccount (k8s_api.py); everything else goes through an MCP
    server named in mcp.json."""
    if source.startswith("k8s-") or source.startswith("cilium-"):
        return "kube-apiserver via the network-drift ServiceAccount / RBAC"
    return "MCP service / backend"


def first_strike_unreadable(new_drifts, pending_prev):
    """source-unreadable items failing for the first time in a row. They are
    held back from the digest (and from seen.json, so a second consecutive
    failure is still NEW and emails). One failed read is usually transient —
    k8s_api already retries in-run — but two sweeps in a row is worth mail."""
    return {d.fingerprint for d in new_drifts
            if d.category == "source-unreadable"
            and d.fingerprint not in pending_prev}


def load_pending():
    try:
        with open(PENDING_PATH, encoding="utf-8") as f:
            return set(json.load(f))
    except (FileNotFoundError, ValueError):
        return set()


def save_pending(fingerprints):
    os.makedirs(STATE_DIR, exist_ok=True)
    tmp = PENDING_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(sorted(fingerprints), f)
    os.replace(tmp, PENDING_PATH)


def main():
    if WRITE_ENABLED:
        log("FATAL: WRITE_ENABLED must be False in the detector — refusing to run")
        return 2
    day = datetime.date.today().isoformat()
    eps = endpoints()

    drifts, source_findings = compute_drifts(eps)
    RESULT["sources_failed"] = len(source_findings)

    # --- ack + state-change gate ---
    acked = load_acked()
    active = [d for d in drifts if d.fingerprint not in acked]
    active_fps = {d.fingerprint for d in active}
    seen = load_seen()

    new_drifts = [d for d in active if d.fingerprint not in seen]
    resolved_fps = seen - active_fps

    # Two-strike gate: a source that failed to read for the first time is logged
    # but not mailed, and kept out of seen.json so it is NEW again (and mails)
    # if the next sweep also can't read it.
    held = first_strike_unreadable(new_drifts, load_pending())
    new_drifts = [d for d in new_drifts if d.fingerprint not in held]
    for fp in sorted(held):
        log("source-unreadable %s: first failure, held (emails if the next sweep "
            "also fails)" % fp)

    RESULT.update(new=len(new_drifts), resolved=len(resolved_fps), active=len(active),
                  held_first_strike=len(held))
    log("drift: %d active (%d acked-suppressed), %d new, %d resolved"
        % (len(active), len(drifts) - len(active), len(new_drifts), len(resolved_fps)))
    for d in sorted(active, key=lambda x: (x.category, x.key)):
        new_mark = "NEW" if d.fingerprint not in seen else "known"
        log("DRIFT [%s] %s %s (%s): %s" % (new_mark, d.category, d.key,
                                           d.fingerprint, d.reality))

    if new_drifts:
        body = build_digest(day, new_drifts, len(active))
        notify("network drift — %s" % day, body)
        RESULT["emailed"] = True
    elif resolved_fps:
        log("%d drift item(s) resolved since last sweep, 0 new — silent "
            "(resolved roster is log-only, not emailed)" % len(resolved_fps))
    else:
        log("no state change — silent")

    # Persist AFTER a successful run so a crash never advances the baseline (and a
    # real drift re-fires next run). First-strike unreadable sources stay out of
    # seen.json so a second consecutive failure is NEW and emails.
    save_seen(active_fps - held)
    save_pending({d.fingerprint for d in active if d.category == "source-unreadable"})

    log("NETBOX_SYNC_RESULT=%s" % json.dumps(RESULT, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
