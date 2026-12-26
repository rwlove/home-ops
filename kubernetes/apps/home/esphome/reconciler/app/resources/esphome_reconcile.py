#!/usr/bin/env python3
"""ESPHome compile+OTA reconciler — keep device firmware deployed-from-git.

Detects out-of-date git-tracked ESPHome devices, COMPILES each (a hard
precondition), then OTA-flashes the out-of-date ones ONE AT A TIME, verifying
each is back online before the next. Problems/results-only email per run.

HARD design constraints (repo policy / memory), encoded here:
  * NO MCP broker. Compile+flash run via the esphome CLI INSIDE the esphome-0
    pod (scoped `pods/exec`), reusing the warm /cache. The OTA egress leaves
    esphome-0's Multus NIC on the IoT VLAN — the only path to the devices —
    exactly as the manual dashboard flow does. This process never touches the
    mcp-gateway. (reference_mcp_broker_unsafe_for_unattended_loops)
  * Compile is a HARD gate: a firmware that did not compile green is never
    flashed. A compile failure leaves that device untouched (nothing was
    uploaded), so the run SKIPS it and continues with the next candidate; only
    an OTA or post-flash verify failure stops the run, because only then is a
    device in an unknown state. A device whose compile failed is recorded in
    state (`compile_failures`) and sorted to the BACK of later batches, so one
    device that keeps failing can never starve the rest of the fleet.
  * Trigger = the dashboard's OWN device list (`GET /devices`) for core-version
    drift, PLUS a per-device content hash of the rendered /config file for
    config changes (Renovate `@tag` bumps, hand edits). The dashboard's
    deployed/current version only reflects the esphome CORE version baked at
    last compile, so it MISSES external-component tag bumps — hence the hash.
  * ONE device at a time; verify API (:6053) back up before the next. A core
    image bump marks the whole fleet out-of-date, so MAX_PER_RUN caps each run
    and the rest drain over subsequent runs — never a concurrent mass reflash.
    The cap counts devices ATTEMPTED; offline skips don't consume a slot, so a
    run keeps walking the candidate list until MAX_PER_RUN reachable devices
    have been compiled/flashed (or the list runs out).
  * Offline devices never fail a run. A candidate is TCP-probed on :6053 before
    any compile/OTA; if unreachable it is SKIPPED (not compiled, not flashed, no
    state write) and deferred to a future run — NOT treated as a failure (which
    would stop the run and page). This is what keeps a seasonally-offline device
    (e.g. the winterized pool controller) from failing every run. EXCLUDE_DEVICES
    is the stronger, explicit form: a device on that list is never even a
    candidate. Offline-detection itself belongs to the monitoring stack, so a
    run that ONLY skips offline devices stays silent (no email).
  * notify-mcp email only; silent on a no-op run (problems/results only).
  * Double OFF gate: CronJob `suspend: true` AND `DRY_RUN=true`. DRY_RUN
    compiles candidates (proving the gate) but NEVER uploads and NEVER writes
    state. The single toggle that permits real OTA is DRY_RUN=false.

Env (all optional except where noted; defaults shown):
  NAMESPACE=home  POD=esphome-0  CONTAINER=app
  CONFIG_DIR=/config  STATE_FILE=/config/.esphome-reconciler-state.json
  DASHBOARD=http://<pod IP>:6052    (fetched via exec, inside the pod; the
                                     dashboard binds eth0 only, not localhost)
  MAX_PER_RUN=5
  FORCE_DEVICES=""   (comma-sep config filenames, or "ALL" — bypass detection)
  EXCLUDE_DEVICES="" (comma-sep config filenames NEVER touched — wins over FORCE;
                      e.g. pool-controller.yaml while the pool is winterized)
  DRY_RUN=true       (OFF gate; "false" permits OTA)
  COMPILE_TIMEOUT=1500  UPLOAD_TIMEOUT=300  VERIFY_TIMEOUT=240  VERIFY_POLL=10
  DEVICE_API_PORT=6053
  REACH_ATTEMPTS=3  REACH_TIMEOUT=10   (pre-flight probe: tries x connect timeout)
  NOTIFY_URL=http://notify-mcp.mcp-system:8060/send  AGENT=smart-home-operator

Exit codes: 0 on a clean run OR a device failure that was emailed (the email is
the actionable signal; avoids double-paging via KubeJobFailed). Non-zero ONLY on
an infrastructure failure (cannot init the client, exec, or read /devices).
"""
import base64
import datetime
import json
import os
import sys
import time
import urllib.request

from kubernetes import client, config
from kubernetes.stream import stream

NAMESPACE = os.environ.get("NAMESPACE", "home")
POD = os.environ.get("POD", "esphome-0")
CONTAINER = os.environ.get("CONTAINER", "app")
CONFIG_DIR = os.environ.get("CONFIG_DIR", "/config")
STATE_FILE = os.environ.get("STATE_FILE", "/config/.esphome-reconciler-state.json")
# The dashboard binds only the pod's cluster interface (eth0), so localhost
# refuses. `hostname -i` resolves the pod's own (dynamic) IP from /etc/hosts;
# the curl runs through `sh -c` inside the pod, so this expands there.
DASHBOARD = os.environ.get("DASHBOARD", "http://$(hostname -i | cut -d' ' -f1):6052")
MAX_PER_RUN = int(os.environ.get("MAX_PER_RUN", "5"))
FORCE = [x.strip() for x in os.environ.get("FORCE_DEVICES", "").split(",") if x.strip()]
EXCLUDE = [x.strip() for x in os.environ.get("EXCLUDE_DEVICES", "").split(",") if x.strip()]
DRY_RUN = os.environ.get("DRY_RUN", "true").lower() != "false"
COMPILE_TIMEOUT = int(os.environ.get("COMPILE_TIMEOUT", "1500"))
UPLOAD_TIMEOUT = int(os.environ.get("UPLOAD_TIMEOUT", "300"))
VERIFY_TIMEOUT = int(os.environ.get("VERIFY_TIMEOUT", "240"))
VERIFY_POLL = int(os.environ.get("VERIFY_POLL", "10"))
DEVICE_API_PORT = os.environ.get("DEVICE_API_PORT", "6053")
REACH_ATTEMPTS = int(os.environ.get("REACH_ATTEMPTS", "3"))
REACH_TIMEOUT = int(os.environ.get("REACH_TIMEOUT", "10"))
NOTIFY_URL = os.environ.get("NOTIFY_URL", "http://notify-mcp.mcp-system:8060/send")
AGENT = os.environ.get("AGENT", "smart-home-operator")

_core = None


def log(m):
    print(m, flush=True)


def _die(msg, rc=2):
    """Infrastructure failure: surface via a non-zero exit (KubeJobFailed)."""
    log("FATAL: %s" % msg)
    sys.exit(rc)


def exec_pod(cmd, timeout=60):
    """Run `sh -c <cmd>` in esphome-0. Returns (rc, stdout, stderr).

    rc comes from a sentinel echoed after the command (authoritative across
    client versions); a wall-clock timeout returns rc=124 like `timeout(1)`.

    The bare `echo` before the sentinel forces it onto its OWN line even when
    the command's stdout has no trailing newline (e.g. the dashboard /devices
    JSON) — otherwise the sentinel concatenates onto the last output line, the
    line-based stripping below misses it, and callers get the sentinel glued to
    their payload. `$?` is captured into __rc FIRST, before the echos run, so it
    reflects the command's exit status and not echo's.
    """
    sentinel = "__ESPHOME_RC__:"
    wrapped = "%s; __rc=$?; echo; echo \"%s$__rc\"" % (cmd, sentinel)
    try:
        resp = stream(
            _core.connect_get_namespaced_pod_exec, POD, NAMESPACE,
            container=CONTAINER, command=["/bin/sh", "-c", wrapped],
            stderr=True, stdin=False, stdout=True, tty=False,
            _preload_content=False,
        )
    except Exception as e:  # noqa: BLE001 - any connect failure is a failed exec
        # The websocket handshake itself failed (ApiException 500 "container
        # not found" while esphome-0's container restarts after an OOM kill,
        # or a dropped apiserver connection). Report a failed command so the
        # caller fails this one device and the run still sends its email,
        # instead of dying with a traceback and no results (2026-12-25).
        return 1, "", "[reconciler] exec connect failed: %s: %s" % (
            type(e).__name__, e)
    out, err = [], []
    start = time.time()
    rc = None
    try:
        while resp.is_open():
            if time.time() - start > timeout:
                rc = 124
                break
            resp.update(timeout=1)
            if resp.peek_stdout():
                out.append(resp.read_stdout())
            if resp.peek_stderr():
                err.append(resp.read_stderr())
    finally:
        resp.close()
    sout = "".join(out)
    serr = "".join(err)
    if rc == 124:
        return 124, sout, serr + "\n[reconciler] exec timed out after %ss" % timeout
    for line in sout.splitlines():
        if line.startswith(sentinel):
            try:
                rc = int(line[len(sentinel):].strip())
            except ValueError:
                rc = 1
    sout = "\n".join(l for l in sout.splitlines() if not l.startswith(sentinel))
    if rc is None:
        # No sentinel: the command never ran or was killed. The client parses
        # the exec error channel's message as an exit code, so an exec-level
        # failure (container not running, e.g. esphome-0 restarting after an
        # OOM kill mid-compile) raises ValueError instead of returning one.
        # Treat it as a failed command, not a crash of the whole run.
        try:
            rc = resp.returncode
        except (ValueError, KeyError, IndexError, TypeError) as e:
            serr += "\n[reconciler] exec failed: %s" % e
            rc = None
        if rc is None:
            rc = 1
    return rc, sout, serr


def fetch_devices():
    """Dashboard /devices (fetched from inside the pod on its own IP). Returns
    {configuration_filename: {current, deployed, address, platform, name}}."""
    rc, out, err = exec_pod(
        "curl -s --max-time 20 %s/devices" % DASHBOARD, timeout=30)
    if rc != 0 or not out.strip():
        _die("cannot read dashboard /devices (rc=%s err=%s)" % (rc, err.strip()))
    try:
        data = json.loads(out)
    except Exception as e:  # noqa: BLE001
        _die("dashboard /devices not JSON: %r" % e)
    devs = {}
    for e in data.get("configured", []):
        fn = e.get("configuration")
        if not fn:
            continue
        devs[fn] = {
            "current": e.get("current_version"),
            "deployed": e.get("deployed_version"),
            "address": e.get("address"),
            "platform": e.get("target_platform"),
            "name": e.get("name"),
        }
    return devs


def config_hash(fn):
    rc, out, _ = exec_pod("sha256sum %s/%s" % (CONFIG_DIR, fn), timeout=30)
    if rc != 0:
        return None
    return out.strip().split()[0] if out.strip() else None


def load_state():
    rc, out, err = exec_pod("cat %s 2>/dev/null || echo '{}'" % STATE_FILE, timeout=30)
    # A missing file already yields '{}' with rc 0, so non-zero means the exec
    # itself failed. Treating that as an empty state would baseline-seed every
    # device at its current hash and silently drop pending config updates.
    if rc != 0:
        _die("cannot read state file (rc=%s err=%s)" % (rc, err.strip()))
    try:
        return json.loads(out) if out.strip() else {}
    except Exception:  # noqa: BLE001
        log("WARN: state file unparseable; treating as empty")
        return {}


def save_state(state):
    blob = base64.b64encode(json.dumps(state, indent=2).encode()).decode()
    cmd = ("echo '%s' | python3 -c "
           "\"import sys,base64;open('%s','wb').write(base64.b64decode(sys.stdin.read()))\""
           % (blob, STATE_FILE))
    rc, _, err = exec_pod(cmd, timeout=30)
    if rc != 0:
        log("WARN: could not persist state (rc=%s err=%s)" % (rc, err.strip()))


def is_reachable(address):
    """Bounded TCP probe of the device native-API port from inside esphome-0
    (over the Multus IoT NIC). Unlike verify_online (which POLLS for a post-OTA
    reboot), this answers 'is this device online right now?' — used pre-flight
    so an unreachable device is skipped gracefully instead of hard-failing its
    OTA and stopping the run. A device with no address is unreachable.

    Retries (REACH_ATTEMPTS x REACH_TIMEOUT, in one exec): esphome-0 sits
    directly on the IoT L2, so the first connect to a device it hasn't talked
    to recently waits on ARP, and some ESP radios miss ARP broadcasts for
    seconds. A single 4s try marked a live proxy offline on 2026-11-24.
    """
    if not address:
        return False
    probe = ("python3 -c \"import socket,time\n"
             "for i in range(%d):\n"
             "  try:\n"
             "    socket.create_connection(('%s',%s),timeout=%d).close();print('UP');break\n"
             "  except OSError:\n"
             "    time.sleep(2)\""
             % (REACH_ATTEMPTS, address, DEVICE_API_PORT, REACH_TIMEOUT))
    rc, out, _ = exec_pod(probe,
                          timeout=REACH_ATTEMPTS * (REACH_TIMEOUT + 2) + 10)
    return rc == 0 and "UP" in out


def verify_online(address):
    """Poll the device native-API port from inside esphome-0 (over the Multus
    IoT NIC) until it accepts a connection, i.e. the device rebooted cleanly."""
    probe = ("python3 -c \"import socket;socket.setdefaulttimeout(4);"
             "socket.create_connection(('%s',%s));print('UP')\""
             % (address, DEVICE_API_PORT))
    deadline = time.time() + VERIFY_TIMEOUT
    while time.time() < deadline:
        rc, out, _ = exec_pod(probe, timeout=10)
        if rc == 0 and "UP" in out:
            return True
        time.sleep(VERIFY_POLL)
    return False


def notify(subject, body):
    data = json.dumps({"subject": subject, "body": body, "agent": AGENT}).encode()
    req = urllib.request.Request(
        NOTIFY_URL, data=data, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.getcode()


def classify(devs, state):
    """Return (candidates, seeded). candidate = (fn, reason). `seeded` = untracked
    devices whose baseline hash we recorded this run (no flash)."""
    candidates, seeded = [], []
    forced_all = "ALL" in FORCE
    excluded = [fn for fn in sorted(devs) if fn in EXCLUDE]
    if excluded:
        log("excluded (EXCLUDE_DEVICES — never a candidate): %s" % ", ".join(excluded))
    for fn in sorted(devs):
        if fn in EXCLUDE:
            continue  # explicit do-not-touch; wins over FORCE and all detection
        d = devs[fn]
        cur = config_hash(fn)
        if cur is None:
            log("WARN: cannot hash %s — skipping" % fn)
            continue
        drift = (d["deployed"] and d["current"] and d["deployed"] != d["current"])
        prev = state.get(fn)
        if forced_all or fn in FORCE:
            candidates.append((fn, "forced"))
        elif prev is None:
            # Untracked and not version-drifted: record baseline, do NOT flash.
            # (Avoids reflashing healthy devices on adoption; genuinely-stale
            # backlog is handled via FORCE_DEVICES / version drift.)
            if drift:
                candidates.append((fn, "core-version-drift %s->%s"
                                   % (d["deployed"], d["current"])))
            else:
                state[fn] = {"hash": cur}
                seeded.append(fn)
        elif prev.get("hash") != cur:
            candidates.append((fn, "config-changed"))
        elif drift:
            candidates.append((fn, "core-version-drift %s->%s"
                               % (d["deployed"], d["current"])))
    # Devices whose compile failed recently go last (fewest failures first,
    # then by name), so a persistently failing build can't hold the head of
    # every batch.
    candidates.sort(key=lambda c: (state.get(c[0], {}).get("compile_failures", 0), c[0]))
    return candidates, seeded


class CompileFailed(RuntimeError):
    """Compile failed: nothing was uploaded, the device is untouched."""


# ESPHome prints the error ABOVE the YAML it quotes ("Failed config", the
# message, then the offending block), so a blind tail drops the one line that
# says what broke: the 2026-12-20 ratgdo email showed only the quoted YAML.
# Start the excerpt at the first error marker instead; fall back to the tail.
_ERROR_MARKERS = ("Failed config", "ERROR", "error:", "Error:")
EXCERPT_MAX_LINES = 30
TAIL_LINES = 8


def failure_excerpt(out, err, max_lines=EXCERPT_MAX_LINES):
    """The part of an esphome run's output that explains a failure."""
    lines = (out or "").splitlines() + (err or "").splitlines()
    for i, line in enumerate(lines):
        if any(m in line for m in _ERROR_MARKERS):
            excerpt = lines[i:i + max_lines]
            rest = len(lines) - i - len(excerpt)
            if rest > 0:
                excerpt.append("[... %d more lines]" % rest)
            return "\n".join(excerpt)
    return "\n".join(lines[-TAIL_LINES:])


def flash_one(fn, devs, state):
    """Compile (hard gate) then OTA one device; verify online. Returns a result
    dict. Raises CompileFailed when the build fails (device untouched, caller
    continues) and RuntimeError on an OTA/verify failure (caller stops the run)."""
    addr = devs[fn]["address"]
    log("=== %s (%s) — compiling ===" % (fn, addr))
    rc, out, err = exec_pod(
        "esphome compile %s/%s" % (CONFIG_DIR, fn), timeout=COMPILE_TIMEOUT)
    if rc != 0:
        why = "timed out after %ss" % COMPILE_TIMEOUT if rc == 124 else "rc=%s" % rc
        raise CompileFailed("compile FAILED (%s) for %s:\n%s"
                            % (why, fn, failure_excerpt(out, err)))
    log("compile OK: %s" % fn)
    if DRY_RUN:
        log("DRY_RUN: skipping OTA for %s (no upload, no state write)" % fn)
        return {"fn": fn, "status": "dry-run-compiled"}
    log("=== %s — OTA upload ===" % fn)
    rc, out, err = exec_pod(
        "esphome upload %s/%s --device %s" % (CONFIG_DIR, fn, addr),
        timeout=UPLOAD_TIMEOUT)
    if rc != 0:
        raise RuntimeError("OTA FAILED (rc=%s) for %s:\n%s"
                           % (rc, fn, failure_excerpt(out, err)))
    log("OTA OK: %s — verifying online" % fn)
    if not verify_online(addr):
        raise RuntimeError("%s did not come back on :%s within %ss after OTA "
                           "(possible boot-loop — STOPPING run)"
                           % (fn, DEVICE_API_PORT, VERIFY_TIMEOUT))
    cur = config_hash(fn)
    if cur:
        state[fn] = {"hash": cur}  # also clears any compile_failures count
        save_state(state)
    log("VERIFIED online: %s" % fn)
    return {"fn": fn, "status": "flashed"}


def main():
    global _core
    try:
        config.load_incluster_config()
        _core = client.CoreV1Api()
    except Exception as e:  # noqa: BLE001
        _die("cannot init in-cluster k8s client: %r" % e)

    mode = "DRY-RUN" if DRY_RUN else "LIVE"
    log("esphome-reconciler start (%s, max_per_run=%d, force=%s, exclude=%s)"
        % (mode, MAX_PER_RUN, FORCE or "-", EXCLUDE or "-"))

    devs = fetch_devices()
    log("dashboard reports %d configured devices" % len(devs))
    state = load_state()

    candidates, seeded = classify(devs, state)
    if seeded:
        log("baseline-seeded (untracked, not flashed): %s" % ", ".join(seeded))
        if not DRY_RUN:
            save_state(state)  # DRY_RUN never persists state (docstring contract)

    if not candidates:
        log("no out-of-date devices — silent no-op run")
        log("RECONCILE_RESULT=noop")
        return 0

    log("candidates: %s" % ", ".join("%s(%s)" % (f, r) for f, r in candidates))

    # MAX_PER_RUN caps devices ATTEMPTED (reachable -> compile/flash), not
    # candidates considered: an offline skip costs nothing, so it must not burn
    # a slot — the walk moves on to the next candidate until the cap is filled.
    results, failure, compile_failed, deferred = [], None, [], []
    attempted = 0
    for i, (fn, reason) in enumerate(candidates):
        if attempted >= MAX_PER_RUN:
            deferred = candidates[i:]
            break
        # Pre-flight reachability: an offline device is skipped (not a failure),
        # so it never stops the run or pages. Deferred to a future run; when it
        # comes back online it is still a candidate (no state was written).
        addr = devs[fn].get("address")
        if not is_reachable(addr):
            log("SKIP (offline): %s @ %s — unreachable on :%s, deferring"
                % (fn, addr or "no-address", DEVICE_API_PORT))
            results.append({"fn": fn, "status": "skipped-offline", "reason": reason})
            continue
        attempted += 1
        try:
            res = flash_one(fn, devs, state)
            res["reason"] = reason
            results.append(res)
        except CompileFailed as e:
            log("SKIP (compile failed, device untouched): %s" % e)
            compile_failed.append((fn, str(e)))
            if not DRY_RUN:
                entry = state.setdefault(fn, {})
                entry["compile_failures"] = entry.get("compile_failures", 0) + 1
                save_state(state)
            continue
        except RuntimeError as e:
            log("STOP: %s" % e)
            failure = (fn, str(e))
            break  # do not cascade into the next device in an unknown state

    log("attempted %d/%d%s" % (attempted, MAX_PER_RUN,
                               " | deferred: %s" % ", ".join(f for f, _ in deferred)
                               if deferred else ""))

    # ---- report (problems/results only) ----
    flashed = [r["fn"] for r in results if r["status"] == "flashed"]
    compiled = [r["fn"] for r in results if r["status"] == "dry-run-compiled"]
    skipped = [r for r in results if r["status"] == "skipped-offline"]
    # An offline skip alone never emails (offline-detection is the monitoring
    # stack's job, and nagging here would re-alert on known-offline states). It
    # rides along as context only when an email is already going out for a
    # flash / failure / dry-run compile.
    send = (bool(flashed) or failure is not None or bool(compile_failed)
            or (DRY_RUN and bool(compiled)))
    if not send:
        log("RECONCILE_RESULT=noop-no-action skipped=%d" % len(skipped))
        return 0

    day = datetime.datetime.now().strftime("%Y-%m-%d %H:%M %Z")
    lines = ["**ESPHome reconciler** — %s (%s)" % (day, mode), ""]
    if flashed:
        lines.append("**Flashed & verified online:**")
        lines += ["- `%s` — %s" % (r["fn"], r["reason"]) for r in results
                  if r["status"] == "flashed"]
    if compiled:
        lines.append("**Dry-run compiled OK (not flashed):**")
        lines += ["- `%s` — %s" % (r["fn"], r["reason"]) for r in results
                  if r["status"] == "dry-run-compiled"]
    if skipped:
        lines += ["", "**Skipped (offline — deferred to a future run):**"]
        lines += ["- `%s` — %s" % (r["fn"], r["reason"]) for r in skipped]
    if compile_failed:
        lines += ["", "**Compile failed (not flashed, device untouched; retried "
                  "later, behind the other devices):**"]
        for f, err in compile_failed:
            lines += ["- `%s`" % f, "```", err[:600], "```"]
    if failure:
        lines += ["", "**FAILED (run stopped):**", "- `%s`" % failure[0],
                  "```", failure[1][:600], "```"]
    if deferred:
        lines += ["", "**Deferred to next run (per-run cap %d):**" % MAX_PER_RUN]
        lines += ["- `%s` — %s" % (f, r) for f, r in deferred]

    subject = "esphome-reconciler: %d flashed%s%s%s%s" % (
        len(flashed),
        ", %d compiled" % len(compiled) if compiled else "",
        ", %d offline" % len(skipped) if skipped else "",
        ", %d compile failed" % len(compile_failed) if compile_failed else "",
        ", 1 FAILED" if failure else "")
    body = "\n".join(lines)
    try:
        code = notify(subject, body)
        log("emailed via notify-mcp (HTTP %s)" % code)
    except Exception as e:  # noqa: BLE001
        log("WARN: notify-mcp delivery failed: %r" % e)
        # analysis is in the log; do not hard-fail on a delivery hiccup.
    log("RECONCILE_RESULT=flashed=%d compiled=%d skipped=%d compile_failed=%d "
        "failed=%d deferred=%d"
        % (len(flashed), len(compiled), len(skipped), len(compile_failed),
           1 if failure else 0, len(deferred)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
