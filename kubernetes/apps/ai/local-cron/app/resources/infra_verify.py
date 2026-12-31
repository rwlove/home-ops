#!/usr/bin/env python3
"""Deterministic ground-truth backstop for the infra-triage watcher.

Opt-in (INFRA_VERIFY=true, set only on cronjob-infra-triage.yaml): before the
shared triage_run.py send-gate emails a PROBLEM body, two classes of claim the
local model can get wrong are checked against Prometheus. A chunk is dropped
(together with the "next step / fix" chunk that follows it) ONLY when
Prometheus positively contradicts it.

Why: the first manual run of infra-triage (2026-12-05) made 23 grounded tool
calls and still reported "SNMP exporter targets up=1 but zero device-specific
metrics scraped -- no UPS battery/load/runtime or BMC metrics in Prometheus".
Every UPS series (`upsBasicOutputStatus`, `upsAdvBatteryRunTimeRemaining`,
`upsAdvBatteryCapacity`, `upsAdvBatteryReplaceIndicator`, `upsAdvOutputLoad`)
existed for both UPS targets and the BMC job had hundreds of series; the model
had searched for the wrong metric names. The runner then dropped the page only
by accident (see triage_run.is_empty_finding). Per the fleet rule (model
reasoning false positive -> fix deterministically in the harness, not by
prompt-steering) the claims are tested here.

1. MISSING-METRICS CLAIMS. A chunk that says UPS / BMC (iDRAC) / SNMP metrics
   are absent, empty, zero, missing or not scraped is dropped when the series
   exist: every UPS alert-rule metric has >= 1 series, and the BMC job has
   >= BMC_MIN_SERIES series. Scope follows the chunk: UPS-only claims need the
   UPS truth, BMC-only claims need the BMC truth, a generic "SNMP" claim needs
   both.

2. UPS STATE CLAIMS, tested with the SAME conditions as the alert rules in
   observability/exporters/snmp-exporter/app/apc-ups/prometheusrule.yaml over
   the watcher's window (so a brief event earlier in the window keeps the
   claim):
     on battery        upsBasicOutputStatus == 3
     low runtime       on battery AND upsAdvBatteryRunTimeRemaining < 60000
     low capacity      upsAdvBatteryCapacity < 50
     replace flag      upsAdvBatteryReplaceIndicator == 2
     high load         upsAdvOutputLoad > 80
   A claim is dropped only when the underlying series exist (the query
   answers) AND no series met the condition in the window. A chunk that is a
   judgment against a budget/headroom/trend (not a rule-threshold claim) is
   never treated as a state claim.

3. SENTENCE-LEVEL SEMANTICS AND UNITS (added 2026-12-05 after the first
   validation run emailed two false claims inside an otherwise real chunk):
   * battery "past its replace date": checked per UPS against the
     `upsAdvBatteryRecommendedReplaceDate` label (MM/DD/YYYY, on a value-1
     series) vs today. A claim true for every named UPS is kept; false for all
     is dropped; true for only some is REWRITTEN to the verified set (a "both"
     claim about one overdue and one not-overdue unit).
   * "`upsAdvBatteryReplaceIndicator=1` confirms replacement": PowerNet-MIB
     defines 1 = noBatteryNeedsReplacing, 2 = batteryNeedsReplacing, so a
     sentence citing =1 as needing replacement is a semantic contradiction and
     is dropped.
   * runtime figures in hours/minutes: `upsAdvBatteryRunTimeRemaining` is
     TimeTicks (1/100 s), so minutes = value / 6000. A sentence whose every
     runtime figure is more than ~2x off every UPS's live minutes is replaced
     with the verified values (the agent read ticks as seconds: "~36h" for
     ~21 minutes).
   * "N days/months past" / "overdue by N" figures on the replace date (added
     2026-12-07: with today's date in its prompt the model still emailed
     "06/15/2025 (603 days past)" when it was 540) are checked against the
     named UPS's real overdue days. A figure off by more than max(7 days,
     10%) -- widened by the unit's rounding for months/years -- is rewritten
     in place to the real day count; a "N+" figure is a lower bound and only
     fails when the real figure is smaller. Only figures of UPSes actually past their date are checked
     (a false "past" claim is the bullet above).
   Parsing is conservative: a sentence that names no UPS, mentions a budget or
   proposal, or has any unparsable piece is KEPT.

4. SELF-TEST CLAIMS (added 2026-12-06 after a run emailed "UPS self-test last
   run 7+ months ago" for a test 4 days old; earlier runs said "94d old" for
   the same 12/02/2026 date). `upsAdvTestLastDiagnosticsDate` is a MM/DD/YYYY
   LABEL on a value-1 series; `upsAdvTestDiagnosticsResults` 1 = ok,
   2 = failed. Per named UPS (or every UPS when none is named):
   * an age figure tied to the self-test ("self-test 94d old", "diagnostics
     last run 7+ months ago") is contradicted when every UPS's real age is
     outside 0.5x-2x of the figure and more than a week away from it;
   * "self-test overdue / stale / not run" (no figure) is contradicted when
     every UPS tested within SELFTEST_STALE_DAYS;
   * "self-test failed" is contradicted when every result is 1 (ok).
   * "self-test date is in the future / clock skew / NMC time drift"
     (added 2026-12-07: the model, with no date in its prompt, called the
     5-day-old 12/02/2026 test "future -- likely clock skew on NMCs") is
     contradicted when every named UPS's date is on or before today.
   A contradicted self-test claim in a chunk's FIRST sentence is the finding
   itself, so the whole chunk (and a following fix chunk) is dropped. Later in
   a chunk, the age figure is rewritten to the verified age and a stale/failed
   sentence is dropped, so a true finding around it survives.

5. NO-BMC-BY-DESIGN HOSTS (added 2026-12-07: a run said "`security-storage`
   has no BMC SNMP target ... no hardware telemetry; propose adding BMC
   export"). NO_BMC_HOSTS are desktop boards with no BMC/IPMI at all; their
   hardware telemetry is node-exporter (CPU temperatures) plus
   smartctl_exporter (disk SMART), scraped off-cluster. A sentence naming one
   of them that reports a missing BMC / out-of-band / hardware-telemetry gap,
   or proposes adding a BMC export, is dropped; if it is the chunk's FIRST
   sentence the chunk (and a following fix chunk) goes. A sentence that also
   carries a real hardware signal (sectors, a failure, a temperature figure)
   is kept, so a real disk finding is never buried with it. No Prometheus
   query: this is a fact about the hardware. Such a sentence never makes its
   chunk a section-1 missing-metrics claim, and a disk ("SMART self-test
   failed on sdc") is never a section-4 UPS self-test claim.

6. PENDING-REBOOT AND KERNEL-DRIFT CLAIMS (added 2026-12-11: a run emailed
   worker7 on 6.12.0-266 vs -292 on its peers as a "pending reboot". It was
   not: worker7 versionlocks its kernel for the R580 NVIDIA driver, so -292
   was never installed, and node_reboot_required was 0). Truth is the
   node-exporter textfile series written every 30 min by ansible role
   kubernetes/reboot_signal on the CentOS nodes (node_reboot_required, by
   reason) plus node_uname_info. The nodes that export a fresh, successful
   reboot check are the FLEET; spark (Ubuntu) and the off-cluster hosts
   (beast, brain, security-storage) are not in it.
   * a reboot claim ("pending reboot", "needs a reboot", "not yet rebooted
     into") whose every named host is a fleet node with node_reboot_required
     0 over the window is contradicted. If a named node's kernel differs from
     the fleet's most common one, the sentence is REWRITTEN to the verified
     kernels and "no reboot pending" (the drift is still a finding: every
     node should run the same kernel). Otherwise it is dropped. Later
     reboot sentences in the same chunk (the "drain and reboot" proposal)
     and a following fix chunk that proposes a reboot go with it.
   * a kernel/OS drift claim that names only off-fleet hosts is dropped
     (drift between the nodes and beast/brain/security-storage/spark is out
     of scope, by Rob's call on 2026-12-11), and one whose named fleet nodes
     all run the fleet kernel is contradicted. A real drift on a node in
     KERNEL_LOCKED_NODES gets the "held by a versionlock, move it with ..."
     note appended.
   A sentence naming no known host, or a host Prometheus doesn't know, is
   KEPT. A drop or rewrite of the chunk's FIRST sentence that leaves nothing
   behind drops the chunk.

7. NODE-CONDITION CLAIMS (added 2026-12-12: a run emailed MemoryPressure=true
   on master1/master3, CperHardwareErrorFatal=true on worker2 and
   NvmeControllerFault=true on "all CentOS nodes" while every one of those
   conditions read False, and had for days; the model turned the condition
   list into "=true" claims). Truth is kube-state-metrics
   kube_node_status_condition{node, condition, status} over the window. A
   sentence claiming `<Condition>=<true|false|unknown>` (a condition KSM
   exports) is dropped when that status series exists for every named node
   and was 0 for the whole window; a dropped first sentence drops the chunk
   and a following fix chunk. Nodes are named directly, as a range
   ("master1-3, worker1-7") or as "all/every ... nodes". A sentence naming no
   node, a node KSM doesn't know, or a conditional ("if ... =true") is KEPT,
   and so is a claim any named node actually held in the window.

8. NVME ERROR-LOG CLAIMS (added 2026-12-18: a run emailed "Elevated NVMe
   error logs across hosts: worker3 nvme0 (328), ... plan replacements" while
   every drive had 0 media errors and no critical warning, and the counts had
   not moved in a week). The NVMe error log is a lifetime ring of rejected
   admin commands; on these drives it is "Invalid Field in Command" from
   monitoring probes, not a fault. Truth is smartctl_exporter, per host over
   NVME_WINDOW: num_err_log_entries growth (summed per host, because a reboot
   can renumber nvme0/nvme1), max media_errors and max critical_warning. A
   chunk whose FIRST sentence is an error-log claim is dropped (with a
   following fix chunk) when every host it names -- every host when it names
   none -- has 0 media errors, no critical warning and growth of at most
   NVME_ERRLOG_GROWTH_MAX. A chunk that also names a real drive fault (media
   errors, reallocation, wear, I/O error, PCIe/AER, ...), a node smartctl
   doesn't report on, or a host missing from any query is KEPT.

9. BENIGN TEMPERATURE READINGS (added 2026-12-18: a run emailed "storage host
   CPU1 temp at 45C ... within non-critical thresholds but approaching its 87C
   upper-critical mark. Next step: monitor"). A chunk whose headline is a
   temperature reading is dropped (with a following fix chunk) when every
   reading in it is below TEMP_BENIGN_C and it reports no OBSERVED thermal
   fault (throttling, exceeded threshold, failed fan, ...). Figures next to
   threshold words ("its 87C critical mark") are thresholds, not readings; a
   figure after "up"/"rise" is a change and keeps the chunk. No Prometheus:
   the reading being correct doesn't make it actionable.

10. BMC STATUS CLAIMS (added 2026-12-20: two runs emailed "globalSystemStatus
   reports 3 (critical) ... multiple power/critical alerts" and "all combined
   status=3 ... verify iDRAC redundancy at the console". IDRAC-MIB
   ObjectStatusEnum 3 is ok (4 nonCritical, 5 critical) and RedundancyStatusEnum
   3 is full; the model read the ok value as a fault). Truth is every iDRAC
   rollup the DellIdrac* alert rules watch, plus the two redundancy rollups,
   min and max over the window. A chunk whose FIRST sentence puts an iDRAC /
   BMC / PSU subject next to a fault word (critical, warning, degraded, alert,
   failed, redundancy, or "status=3".."6") is dropped (with a following fix
   chunk) when at least BMC_MIN_COMPONENTS rollups answer and every one read
   3 for the whole window. A chunk that also names something the rollups don't
   cover (the SEL, AER / machine-check / PCIe events, disk SMART data, a fan
   stall, lost PSU input, firmware) is KEPT.

11. BATTERY AGE FIGURES (added 2026-12-20: a run emailed "last replace was
   06/04/2025 -- ~6.5 years old" for a 1.5-year-old battery). A "N years old"
   figure in a replace sentence is checked against the last-replace date the
   sentence itself cites (the nearest preceding date after "last replace",
   "replaced" or "installed"; a "recommended" date is never used). A figure off
   by more than max(7 days, 10%), widened by the unit's rounding, is rewritten
   to the real age. Plain arithmetic: no Prometheus.

12. HEALTHY-UPS FINDINGS (added 2026-12-20: runs emailed "Larger rack UPS
   battery aging ... propose monitoring" and "UPS 3000 runtime ~21 min --
   adequate buffer only if load drops" about a unit with nothing wrong). A
   chunk whose headline is about a UPS is dropped (with a following fix
   chunk) when every UPS it names is healthy on every signal: replace
   indicator 1, recommended replace date after today, last replace at most
   BATTERY_MAX_AGE_DAYS ago, last self-test passed within SELFTEST_STALE_DAYS,
   upsBasicOutputStatus 2 (onLine) for the whole window, load <= 80, runtime
   at least HEALTHY_RUNTIME_MIN (the UPSLowRuntime alert's 10 min), battery
   capacity at least UPS_CAPACITY_MIN (95%: a freshly swapped pack or a float
   charge reads 95-100) and no UPS alert firing. A UPS is named by its
   digits ("1500", "UPS-3000", "1500VA") anywhere in the chunk, else by "smaller /
   larger rack UPS" (two UPSes), else by a replace date the chunk cites
   (2026-12-21: the date route alone missed the 1500, whose dates moved with
   its battery swap, while the 3000's stayed put). A chunk naming both is
   dropped only when both are healthy. A chunk naming a node, or any real
   condition (on battery, a failure, firmware / NMC, cabling, SPOF, a
   temperature, an overdue date) is KEPT; so is every chunk when any of those
   series is missing. A chunk that
   mentions calibration is dropped only when upsAdvTestCalibrationResults
   reads 1 (ok) or 2 (invalidCalibration: never run, and runtime calibration
   is not run here by policy); 3 (in progress, the UPS is deliberately
   discharging) or a missing series keeps it.

13. DETERMINISTIC RE-CHECK OF BATTERY-DUE FINDINGS (added 2026-12-20). A
   replace date can't pass and un-pass in the 15-minute wait except by a
   battery swap, which Prometheus sees, so recheck_verdict() answers such an
   item from Prometheus instead of re-asking the model: "present" when every UPS it names is due (recommended replace date
   before today, replace indicator 2, or last replace more than
   BATTERY_MAX_AGE_DAYS ago), "cleared" when none is, None (ask the agent)
   when it names no known UPS, the claim is mixed, or any query fails.
   triage_run calls it from run_recheck when INFRA_VERIFY is on.

14. BMC METRIC-FAMILY GAP CLAIMS (added 2026-12-31: a run emailed "Storage
   host BMC telemetry gap: snmp-exporter-dell-idrac only exposes powerSupply*
   metrics; fan status, inlet temperature, and thermal zones are not
   exported" while the job had 6 coolingDevice* and 4 temperatureProbe*
   series). Section 1 missed it: "not exported" sat too far from a metrics
   word, and its whole-job series count can't answer a per-family claim. A
   chunk whose headline names an iDRAC/BMC subject, a telemetry-gap phrase
   ("only exposes", "not exported/scraped/collected", "telemetry gap", "no
   fan metrics", "temperature series missing") and one or more metric
   families (fans, temperatures, power supplies, disks) is dropped when every
   named family has >= 1 series in the BMC job. A family with no series, a
   headline naming no family, or a hardware-fault word (failed, degraded,
   predictive, a degrees-C figure) keeps it.

FAIL-SAFE DIRECTION: PROM_URL unset, Prometheus unreachable, an empty or
unparseable result -> the body is returned UNCHANGED. A verify failure must
never bury a real finding.

Stdlib only -- no deps, matches the rest of this app.
"""
import os
import re

import cilium_verify  # reuse _query / _drop_claims (same discipline)
import longhorn_verify  # reuse its markdown chunk splitter

WINDOW = "6h"  # matches the infra-triage cadence
BMC_MIN_SERIES = 20  # the BMC job exposes hundreds; any real scrape clears this

UPS_RULE_METRICS = (
    "upsBasicOutputStatus",
    "upsAdvBatteryRunTimeRemaining",
    "upsAdvBatteryCapacity",
    "upsAdvBatteryReplaceIndicator",
    "upsAdvOutputLoad",
)
UPS_JOB = "snmp-exporter-apc-ups"
BMC_JOB = "snmp-exporter-dell-idrac"

# --- claim detection ---------------------------------------------------------
_UPS = re.compile(r"(?i)\bups(es)?\b|\bapc\b|upsAdv|upsBasic")
_BMC = re.compile(r"(?i)\bidrac\b|\bbmc\b|\bracadm\b|power[ \t-]*suppl|\bchassis\b")
_SNMP = re.compile(r"(?i)\bsnmp\b|\bexporter\b")

# Hosts with no BMC/IPMI by design (section 5). security-storage is a 2006-era
# Intel desktop board; ansible roles/server/hw-exporters installs its exporters.
NO_BMC_HOSTS = ("security-storage",)
_NO_BMC_HOST = re.compile(r"(?i)" + "|".join(
    re.escape(h).replace(r"\-", r"[ \t_-]?") for h in NO_BMC_HOSTS))
_BMC_WORD = r"(?:bmc|idrac|ipmi|out[ \t-]of[ \t-]band)"
_BMC_GAP = re.compile(
    r"(?i)\b(?:no|missing|without|lacks?|lacking|absent)\b[^.\n]{0,60}?\b" + _BMC_WORD + r"\b"
    r"|\b" + _BMC_WORD + r"\b[^.\n]{0,40}?\b(?:missing|absent|not[ \t]+(?:found|configured|scraped|present))\b"
    r"|\b(?:add|adding|deploy|deploying|enable|enabling|configure|set[ \t]*up|export)\b[^.\n]{0,40}?\b" + _BMC_WORD + r"\b"
    r"|\bno[ \t]+(?:hardware|hw)[ \t]+(?:telemetry|metrics|monitoring)\b")
_HW_FINDING = re.compile(
    r"(?i)realloc|pending[ \t]+sector|uncorrect|\bcrc\b|predict|degrad|"
    r"\bfail(?:ed|ing|ure|s)?\b|overheat|\b\d+(?:\.\d+)?[ \t]*\u00b0?[ \t]*C\b")
_NO_BMC_WHY = "host has no BMC by design"


def is_no_bmc_by_design(sentence):
    """A sentence about a NO_BMC_HOSTS host that only reports its (by-design)
    missing BMC / hardware telemetry or proposes adding a BMC export."""
    return bool(_NO_BMC_HOST.search(sentence) and _BMC_GAP.search(sentence)
                and not _HW_FINDING.search(sentence))
_MISSING = re.compile(
    r"(?i)(\bno\b|\bzero\b|\bmissing\b|\bempty\b|\babsent\b|\bnot[ \t]+(?:being[ \t]+)?"
    r"(?:scraped|exported|collected|reporting|returned)|\bwithout\b|\bblind\b|"
    r"\bno[ \t]+data\b|\bnothing\b)"
)
_METRICS = re.compile(r"(?i)\bmetrics?\b|\bseries\b|\btelemetry\b|\bOIDs?\b")


def is_missing_metrics_claim(chunk):
    """UPS/BMC/SNMP telemetry claimed absent. Needs a device-or-exporter
    subject in the chunk, and -- in ONE sentence -- an absence word within a few
    words of a metrics word ("zero ... metrics", "no UPS metrics", "metrics ...
    missing"). The proximity rule matters: the 2026-12-05 validation run had a
    mixed chunk ("telemetry confirms ... with no run-down calibration since")
    that the looser any-word-anywhere test classed as a missing-metrics claim and
    dropped whole, taking a TRUE finding with it."""
    if not (_UPS.search(chunk) or _BMC.search(chunk) or _SNMP.search(chunk)):
        return False
    for m in _SENT.finditer(chunk):
        sent = m.group(0)
        for a in _MISSING.finditer(sent):
            lo, hi = max(0, a.start() - 40), a.end() + 40
            if _METRICS.search(sent[lo:hi]):
                return True
    return False


# --- 14. BMC metric-family gap claims ----------------------------------------
# (family, words naming it, a metric the dell module exports for it)
BMC_FAMILIES = (
    ("fan", re.compile(r"(?i)\bfans?\b|\bcooling\b"), "coolingDeviceReading"),
    ("temperature", re.compile(r"(?i)\btemp\w*|\bthermal\b|\binlet\b|\bexhaust\b"),
     "temperatureProbeReading"),
    ("power-supply", re.compile(r"(?i)power[ \t-]*suppl\w*|\bpsus?\b"), "powerSupplyStatus"),
    ("disk", re.compile(r"(?i)\b(?:physical[ \t]+)?disks?\b|\bdrives?\b"),
     "physicalDiskComponentStatus"),
)
_BMC_SUBJ = re.compile(_BMC.pattern + "|" + re.escape(BMC_JOB))
_FAMILY_WORD = r"(?:fans?|cooling|temp\w*|thermal|inlet|psus?|power[ \t-]*suppl\w*|disks?)"
# Bare "missing"/"absent" is NOT a gap phrase: "PSU 2 missing" is a hardware
# fault. They count only right after a metrics noun ("fan metrics missing").
_FAMILY_GAP = re.compile(
    r"(?i)\bonly[ \t]+(?:exposes|exposing|exports|exporting|reports|returns|provides|collects|scrapes)\b"
    r"|\bnot[ \t]+(?:being[ \t]+)?(?:exported|exposed|scraped|collected|walked|polled|included)\b"
    r"|\b(?:telemetry|metrics?|monitoring|coverage|visibility)[ \t]+gap\b"
    r"|\bno[ \t]+" + _FAMILY_WORD + r"[ \t]+(?:metrics?|series|telemetry|OIDs?)\b"
    r"|\b(?:metrics?|series|telemetry|OIDs?)[ \t]+(?:are[ \t]+|is[ \t]+)?(?:missing|absent)\b")


def bmc_family_gap(sentence):
    """The BMC metric families a sentence claims are not exported, or () when
    it makes no such claim (section 14)."""
    if not (_BMC_SUBJ.search(sentence) and _FAMILY_GAP.search(sentence)):
        return ()
    if _HW_FINDING.search(sentence):
        return ()
    return tuple(name for name, rx, _ in BMC_FAMILIES if rx.search(sentence))


def _headline_family_gap(chunk):
    first = next((m.group(0) for m in _SENT.finditer(chunk) if m.group(0).strip()), "")
    return bmc_family_gap(first)


def bmc_families_present(q, families, log=None):
    """True when every named family has >= 1 series in the BMC job."""
    metric = {name: m for name, _, m in BMC_FAMILIES}
    counts = {f: _count(q, 'count(%s{job="%s"})' % (metric[f], BMC_JOB)) for f in families}
    if log:
        log("infra-verify: bmc family series %s"
            % " ".join("%s=%d" % kv for kv in sorted(counts.items())))
    return all(n >= 1 for n in counts.values())


# A chunk judging a value against a budget / headroom / trend is not a bare
# rule-threshold claim -- the thresholds below do not disprove it.
_JUDGMENT = re.compile(r"(?i)graceful|budget|headroom|trend|approach|margin|unverified")

_STATE_CLAIMS = (
    # name, regex, ground-truth "condition met in window" expr
    ("on-battery",
     re.compile(r"(?i)on[ \t-]+battery|running[ \t]+on[ \t]+battery|power[ \t]+(?:outage|loss)|"
                r"mains[ \t]+(?:loss|failure)"),
     "count(max_over_time(upsBasicOutputStatus[%s]) == 3)"),
    ("low-runtime",
     re.compile(r"(?i)low[ \t]+(?:battery[ \t]+)?runtime|runtime[ \t]+(?:is[ \t]+)?(?:critically[ \t]+)?low|"
                r"runtime[ \t]+(?:below|under|<)"),
     "count((max_over_time(upsBasicOutputStatus[%s]) == 3) and "
     "(min_over_time(upsAdvBatteryRunTimeRemaining[%s]) < 60000))"),
    ("low-capacity",
     re.compile(r"(?i)low[ \t]+battery[ \t]+(?:capacity|charge)|battery[ \t]+(?:capacity|charge)"
                r"[ \t]+(?:is[ \t]+)?(?:low|below|under|<)|battery[ \t]+(?:is[ \t]+)?low|"
                r"battery[ \t]+depleted"),
     "count(min_over_time(upsAdvBatteryCapacity[%s]) < 50)"),
    ("replace-flag",
     re.compile(r"(?i)replace[ \t]+(?:the[ \t]+)?batter|battery[ \t]+replace(?:ment)?[ \t]+"
                r"(?:flag|indicator|needed|required|due)|needs?[ \t]+(?:a[ \t]+)?(?:new[ \t]+)?batter"),
     "count(max_over_time(upsAdvBatteryReplaceIndicator[%s]) == 2)"),
    ("high-load",
     re.compile(r"(?i)high[ \t]+load|overload|load[ \t]+(?:is[ \t]+)?(?:high|above|over|exceed)|"
                r"load[ \t]+(?:>|above)[ \t]*80"),
     "count(max_over_time(upsAdvOutputLoad[%s]) > 80)"),
)
# "series exist" probe per claim: the metric the condition is read from.
_STATE_BASE = {
    "on-battery": ("upsBasicOutputStatus",),
    "low-runtime": ("upsBasicOutputStatus", "upsAdvBatteryRunTimeRemaining"),
    "low-capacity": ("upsAdvBatteryCapacity",),
    "replace-flag": ("upsAdvBatteryReplaceIndicator",),
    "high-load": ("upsAdvOutputLoad",),
}


# A battery-replacement chunk about the recommended replace DATE / age is a
# different signal from the replace INDICATOR; the indicator series never
# disproves it (it is judged per UPS by the sentence pass below).
_REPLACE_DATE_CTX = re.compile(r"(?i)\bdate\b|overdue|past[ \t]+(?:due|its|the|their)|\bage\b|\byears?\b|expired")


def state_claim_kinds(chunk):
    """Rule-threshold state claims a chunk makes (UPS subject required)."""
    if not _UPS.search(chunk) or _JUDGMENT.search(chunk):
        return []
    kinds = [name for name, rx, _ in _STATE_CLAIMS if rx.search(chunk)]
    if "replace-flag" in kinds and _REPLACE_DATE_CTX.search(chunk):
        kinds.remove("replace-flag")
    return kinds


def _q(prom_url, query):
    return query or (lambda expr: cilium_verify._query(prom_url, expr))


def _count(q, expr):
    """Series count from a count()/instant query; empty vector -> 0."""
    vals = q(expr)
    return int(sum(vals)) if vals else 0


def ups_metrics_present(q, log=None):
    missing = [m for m in UPS_RULE_METRICS if _count(q, "count(%s)" % m) < 1]
    if log:
        log("infra-verify: ups rule metrics present=%d/%d%s"
            % (len(UPS_RULE_METRICS) - len(missing), len(UPS_RULE_METRICS),
               " missing=" + ",".join(missing) if missing else ""))
    return not missing


def bmc_metrics_present(q, log=None):
    n = _count(q, 'count({job="%s"})' % BMC_JOB)
    if log:
        log("infra-verify: bmc job series=%d (floor %d)" % (n, BMC_MIN_SERIES))
    return n >= BMC_MIN_SERIES


def _is_claim_any(chunk):
    return is_missing_metrics_claim(chunk) or bool(state_claim_kinds(chunk))


# --- 3. sentence-level semantics and units ----------------------------------
Q_REPLACE_DATE = "upsAdvBatteryRecommendedReplaceDate"
Q_RUNTIME = "upsAdvBatteryRunTimeRemaining"
RUNTIME_TOLERANCE = 2.0  # a figure within 2x of a live value is kept

_SENT = re.compile(r".+?(?:[.!?](?:\*\*|__)?(?=\s|$)|$)", re.S)
_DATE_CLAIM = re.compile(
    r"(?i)(?:past|overdue|expired|beyond|exceed\w*)[^.\n]{0,40}replace|"
    r"replace[^.\n]{0,40}(?:date|due)[^.\n]{0,20}(?:passed|past|overdue)|"
    r"batter\w*[^.\n]{0,30}(?:overdue|past[ \t]+(?:due|their|its|the)?[ \t]*(?:recommended[ \t]+)?replace)"
)
_FUTURE = re.compile(r"(?i)approach|upcoming|\bsoon\b|\bwill\b|within|in[ \t]+\d+[ \t]+(?:days?|months?|years?)")
_BOTH = re.compile(r"(?i)\bboth\b|\ball\b|\beach\b|\bbatteries\b|\bunits\b|\bups(?:es)?\b[^.\n]{0,12}\bbatteries\b")
_INDICATOR_ONE = re.compile(r"(?i)ReplaceIndicator[`'\"]?[ \t]*(?:=|==|is|:|of|equals|reads|value)?[ \t]*[`'\"]?1\b")
_INDICATOR_OK = re.compile(
    r"(?i)no[ \t]+(?:battery[ \t]+)?replac|not[ \t]+(?:need|require|due)|noBattery|"
    r"\bok\b|healthy|normal|\bfine\b|nothing[ \t]+to[ \t]+replace|no[ \t]+action"
)
# --- 4. self-test claims ------------------------------------------------------
Q_TEST_DATE = "upsAdvTestLastDiagnosticsDate"
Q_TEST_RESULT = "upsAdvTestDiagnosticsResults"
# NMC schedule biweeklySinceLastTest (both units) = 14d; one missed test plus a
# week of slack.
SELFTEST_STALE_DAYS = 21
_ST = r"(?:self[ \t-]?tests?|diagnostics?)"
_SELFTEST = re.compile(r"(?i)" + _ST)
# Disk subjects: a SMART self-test is a disk test, never a UPS one. Without this
# a real "SMART self-test failed on sdc" was dropped because every UPS passed.
_DISK = re.compile(r"(?i)\bsmart(?:ctl)?\b|\bdisks?\b|\bdrives?\b|\bnvme\d*(?:n\d+)?\b|"
                   r"\bsd[a-z]{1,2}\b|\bssds?\b|\bhdds?\b")
_UNIT_DAYS = (("y", 365.25), ("mo", 30.44), ("m", 30.44), ("w", 7.0), ("d", 1.0))
_AGE = re.compile(
    r"(?i)" + _ST + r"[^;\n]{0,50}?(?P<age>~?[ \t]*(?P<num>\d+(?:\.\d+)?)\+?[ \t]*"
    r"(?P<unit>d|days?|w|wks?|weeks?|mo|mos|months?|y|yrs?|years?)[ \t]+(?:old|ago))"
)
_STALE = re.compile(
    r"(?i)" + _ST + r"[^.,;\n]{0,40}\b(?:overdue|stale|out[ \t-]of[ \t-]date|lapsed|"
    r"(?:has[ \t]*n[o']t|not|never)[ \t]+(?:been[ \t]+)?run)|"
    r"\b(?:overdue|stale|missed)[ \t]+(?:ups[ \t]+)?" + _ST
)
_FAILED = re.compile(
    r"(?i)" + _ST + r"[^.\n]{0,40}\bfail(?:ed|ing|ure)\b|\bfail(?:ed|ing)[ \t]+(?:ups[ \t]+)?" + _ST
)
# A self-test date called future-dated, or blamed on a wrong NMC clock. A bare
# "in the future" is NOT matched: "run another self-test in the future" is a
# proposal, not a date claim.
_SKEW = re.compile(
    r"(?i)\(future\b|\bfuture[ \t-]+dated\b|\bfuture[ \t]+date\b|"
    r"\b(?:is|are|lies|appears|shows?)[ \t]+(?:to[ \t]+be[ \t]+)?in[ \t]+the[ \t]+future\b|"
    r"\bclock[ \t-]*(?:skew|drift|error|is[ \t]+(?:wrong|off|ahead|behind))|"
    r"\b(?:time|date)[ \t-]*(?:skew|drift)|\bskew(?:ed)?\b|"
    r"\bwrong[ \t]+(?:clock|system[ \t]+time|time|date)\b"
)
_SKEW_WHY = "self-test date is not in the future"
_CONDITIONAL = re.compile(r"(?i)\bif\b|\bwould\b|\bshould\b|\bcould\b|\bunless\b|in[ \t]+case")


# A finding's headline: its lead up to the first " — ", ":" or bold-close; the
# whole sentence when it has none.
_HEADLINE = re.compile(r"(?s)^(.*?)(?:\s[\u2014\u2013-]\s|\*\*:|:\*\*|:\s|$)")


def _age_days(num, unit):
    u = unit.lower()
    for prefix, days in _UNIT_DAYS:
        if u.startswith(prefix):
            return float(num) * days
    return None


def _selftest_fix(sent, ctx):
    """(new_or_empty, reason) for a contradicted self-test claim, else None."""
    tests = ctx.get("tests") or {}
    if not tests or not _SELFTEST.search(sent):
        return None
    if _DISK.search(sent) and not _UPS.search(sent):
        return None  # a disk SMART self-test, not a UPS one
    named = _named_targets(sent, list(tests)) or list(tests)
    if any(tests[t] is None for t in named):
        return None  # an unparsable date never disproves anything
    ages = {t: (ctx["today"] - tests[t]).days for t in named}
    verified = "[verified: last self-test %s]" % ", ".join(
        "%s %s (%dd ago, %s)" % (t, tests[t].strftime("%Y-%m-%d"), ages[t],
                                 {1: "passed", 2: "failed"}.get(ctx["results"].get(t), "result unknown"))
        for t in sorted(named))
    if _SKEW.search(sent) and not _CONDITIONAL.search(sent):
        if all(a >= 0 for a in ages.values()):
            return "", _SKEW_WHY + " (every named UPS tested on/before today)"
    m = _AGE.search(sent)
    if m and not _FUTURE.search(sent[m.start("age"):]):
        claimed = _age_days(m.group("num"), m.group("unit"))
        if claimed is not None and all(
                not (claimed / 2.0 <= a <= claimed * 2.0) and abs(claimed - a) > 7
                for a in ages.values()):
            return (sent[:m.start("age")] + verified + sent[m.end("age"):],
                    "self-test age disagrees with %s" % Q_TEST_DATE)
        return None
    if _STALE.search(sent) and not _CONDITIONAL.search(sent):
        if all(0 <= a <= SELFTEST_STALE_DAYS for a in ages.values()):
            return "", "self-test is not stale (every named UPS tested <= %dd ago)" % SELFTEST_STALE_DAYS
    if _FAILED.search(sent) and not _CONDITIONAL.search(sent):
        if all(ctx["results"].get(t) == 1 for t in named):
            return "", "self-test did not fail (%s=1)" % Q_TEST_RESULT
    return None


_RUNTIME_WORD = re.compile(r"(?i)run[ \t-]?time|runtime|battery[ \t]+life|remaining[ \t]+on[ \t]+battery")
_RUNTIME_BUDGET = re.compile(r"(?i)graceful|budget|shutdown|threshold|window|\bneeds?\b|require|at[ \t]+least|target|slo")
_FIGURE = re.compile(r"(?i)(\d+(?:\.\d+)?)[ \t]*(h(?:ours?|rs?)?|m(?:in(?:ute)?s?)?)\b")


def _target_digits(target):
    m = re.search(r"(\d{3,5})", target or "")
    return m.group(1) if m else None


def _named_targets(sentence, targets):
    named = [t for t in targets if _target_digits(t) and _target_digits(t) in sentence]
    if not named and _BOTH.search(sentence):
        named = list(targets)
    return named


def _parse_date(text):
    import datetime
    try:
        return datetime.datetime.strptime(text.strip(), "%m/%d/%Y").date()
    except (ValueError, AttributeError):
        return None


def _series(prom_url, expr, series):
    """[(labels, value)] for an instant query; `series` is the test seam."""
    if series is not None:
        return series(expr)
    import json
    import urllib.parse
    import urllib.request
    url = prom_url + "/api/v1/query?query=" + urllib.parse.quote(expr)
    with urllib.request.urlopen(url, timeout=10) as r:
        data = json.loads(r.read().decode("utf-8", "replace"))
    if data.get("status") != "success":
        raise ValueError("prometheus status=%r" % data.get("status"))
    return [(s["metric"], float(s["value"][1])) for s in data["data"]["result"]]


# --- 3b. overdue figures on the battery replace date ---------------------------
_FIG_UNIT = r"(?P<unit>d|days?|w|wks?|weeks?|mo|mos|months?|y|yrs?|years?)"
_FIG = r"(?P<fig>~?[ \t]*(?P<num>\d+(?:\.\d+)?)(?P<plus>\+)?[ \t]*" + _FIG_UNIT + r")"
_OVERDUE_FIG = (
    re.compile(r"(?i)" + _FIG + r"\b[ \t]*(?:past|overdue|beyond|late|behind|after)\b"),
    re.compile(r"(?i)\b(?:overdue|late|past[ \t]+due|behind)[ \t]+by[ \t]+" + _FIG + r"\b"),
)
_REPLACE_WORD = re.compile(r"(?i)replac")


def _overdue_fix(sent, ctx):
    """(sentence, reason) with each wrong overdue figure rewritten; reason None
    when nothing changed."""
    if (not ctx.get("dates") or not _REPLACE_WORD.search(sent)
            or _SELFTEST.search(sent) or _FUTURE.search(sent)):
        return sent, None
    named = _named_targets(sent, list(ctx["dates"])) or list(ctx["dates"])
    if any(ctx["dates"][t] is None for t in named):
        return sent, None  # an unparsable date never disproves anything
    real = {t: (ctx["today"] - ctx["dates"][t]).days for t in named}
    real = {t: d for t, d in real.items() if d > 0}
    if not real:
        return sent, None
    spans = []
    for rx in _OVERDUE_FIG:
        for m in rx.finditer(sent):
            claimed = _age_days(m.group("num"), m.group("unit"))
            if claimed is None:
                continue
            unit_days = claimed / float(m.group("num")) if float(m.group("num")) else 1.0

            def ok(d):
                small = max(7.0, 0.1 * d)
                if m.group("plus"):  # "16+ months": a lower bound
                    return d >= claimed - small
                # A coarse unit rounds: "18 months" covers ~17.5 to ~19 months.
                return claimed - max(small, unit_days / 2) <= d <= claimed + max(small, unit_days)
            if not any(ok(d) for d in real.values()):
                spans.append((m.start("fig"), m.end("fig")))
    if not spans:
        return sent, None
    if len(real) == 1:
        fixed = "%d days" % next(iter(real.values()))
    else:
        fixed = "[verified: %s]" % ", ".join(
            "%s %d days" % (t, d) for t, d in sorted(real.items()))
    for a, b in sorted(set(spans), reverse=True):
        sent = sent[:a] + fixed + sent[b:]
    return sent, "overdue figure disagrees with upsAdvBatteryRecommendedReplaceDate"


# --- 11. battery age figures ---------------------------------------------------
_DATE_TXT = re.compile(r"(?<![\d/])(\d{1,2}/\d{1,2}/\d{4})(?![\d/])")
_AGE_OLD = re.compile(r"(?i)" + _FIG + r"[ \t]+old\b")
# The date must be the LAST-replace date: a recommended date gives a wrong age.
_LAST_REPLACE_LEAD = re.compile(
    r"(?i)(?:last[ \t_-]*replace\w*|replaced|installed)[^.\n/]{0,20}$")


def _battery_age_fix(sent, ctx):
    """(sentence, reason) with each "N years old" figure that disagrees with the
    last-replace date the sentence cites rewritten; reason None when unchanged."""
    if not _REPLACE_WORD.search(sent) or _SELFTEST.search(sent):
        return sent, None
    spans = []
    for m in _AGE_OLD.finditer(sent):
        cited = [d for d in _DATE_TXT.finditer(sent[:m.start()])
                 if _LAST_REPLACE_LEAD.search(sent[:d.start()])]
        if not cited:
            continue
        date = _parse_date(cited[-1].group(1))
        if date is None or date > ctx["today"]:
            continue
        real = (ctx["today"] - date).days
        claimed = _age_days(m.group("num"), m.group("unit"))
        if claimed is None or not float(m.group("num")):
            continue
        unit_days = claimed / float(m.group("num"))
        small = max(7.0, 0.1 * real)
        if m.group("plus"):
            ok = real >= claimed - small
        else:
            ok = claimed - max(small, unit_days / 2) <= real <= claimed + max(small, unit_days)
        if not ok:
            spans.append((m.start("fig"), m.end("fig"), real))
    if not spans:
        return sent, None
    for a, b, real in sorted(spans, reverse=True):
        fixed = "%.1f years" % (real / 365.25) if real >= 365 else "%d days" % real
        sent = sent[:a] + fixed + sent[b:]
    return sent, "battery age figure disagrees with the cited last-replace date"


def _fix_sentence(sent, ctx):
    """Return (new_sentence_or_None_to_drop, reason) or (sent, None) to keep.

    (4) self-test runs first: a contradicted stale/failed sentence is dropped;
    a contradicted age figure is rewritten in place and the rewritten sentence
    still goes through (1)-(3), since it often also carries a battery date."""
    st = _selftest_fix(sent, ctx)
    if st and not st[0]:
        return st
    new, why = _fix_sentence_core(st[0] if st else sent, ctx)
    if st:
        return new, st[1] + ("; " + why if why else "")
    return new, why


def _fix_sentence_core(sent, ctx):
    # (0) a missing BMC on a host that has none by design (section 5)
    if is_no_bmc_by_design(sent):
        return "", _NO_BMC_WHY
    # (1) replace indicator =1 cited as needing replacement
    if (_INDICATOR_ONE.search(sent) and not _INDICATOR_OK.search(sent)):
        return "", "indicator=1 means no replacement needed"
    # (2) battery past recommended replace date, per UPS
    if _DATE_CLAIM.search(sent) and not _FUTURE.search(sent) and ctx["dates"]:
        targets = list(ctx["dates"])
        named = _named_targets(sent, targets)
        if named:
            past = [t for t in named if ctx["dates"][t] is not None and ctx["dates"][t] < ctx["today"]]
            unknown = [t for t in named if ctx["dates"][t] is None]
            if not unknown and len(past) < len(named):
                if not past:
                    return "", "no named UPS is past its recommended replace date"
                ok_not = [t for t in named if t not in past]
                return ("[verified: only %s past its recommended battery replace date; "
                        "%s not (due %s)]" % (
                            ", ".join(past), ", ".join(ok_not),
                            ", ".join(ctx["dates"][t].strftime("%Y-%m-%d") for t in ok_not))), \
                    "replace-date claim true for only some named UPS"
    # (3b) "N days past" figures on the replace date
    sent, fig_why = _overdue_fix(sent, ctx)
    # (11) "N years old" figures against the cited last-replace date
    sent, age_why = _battery_age_fix(sent, ctx)
    if age_why:
        fig_why = fig_why + "; " + age_why if fig_why else age_why
    # (3) runtime figures vs upsAdvBatteryRunTimeRemaining / 6000
    if _RUNTIME_WORD.search(sent) and not _RUNTIME_BUDGET.search(sent) and ctx["runtime"]:
        figs = []
        for num, unit in _FIGURE.findall(sent):
            mins = float(num) * (60.0 if unit.lower().startswith("h") else 1.0)
            figs.append(mins)
        if figs:
            live = list(ctx["runtime"].values())
            def near(m):
                return any(l / RUNTIME_TOLERANCE <= m <= l * RUNTIME_TOLERANCE for l in live)
            if not any(near(m) for m in figs):
                return ("[verified runtime: %s]" % ", ".join(
                    "%s ~%.0f min" % (t, v) for t, v in sorted(ctx["runtime"].items()))), \
                    "runtime figure disagrees with upsAdvBatteryRunTimeRemaining/6000"
    return sent, fig_why


def _needs_sentence_pass(chunk):
    return bool((_NO_BMC_HOST.search(chunk) and _BMC_GAP.search(chunk))
                or _INDICATOR_ONE.search(chunk) or _DATE_CLAIM.search(chunk)
                or (_RUNTIME_WORD.search(chunk) and _FIGURE.search(chunk))
                or _AGE.search(chunk) or _STALE.search(chunk) or _FAILED.search(chunk)
                or (_SELFTEST.search(chunk) and _SKEW.search(chunk))
                or (_AGE_OLD.search(chunk) and _REPLACE_WORD.search(chunk))
                or any(rx.search(chunk) for rx in _OVERDUE_FIG))


def _sentence_pass(chunk, ctx_fn, log):
    """Rewrite/drop contradicted sentences inside a chunk; others untouched."""
    if not _needs_sentence_pass(chunk):
        return chunk, 0
    ctx = ctx_fn()
    if ctx is None:
        return chunk, 0
    out, changed, first = [], 0, True
    for m in _SENT.finditer(chunk):
        sent = m.group(0)
        if not sent.strip():
            out.append(sent)
            continue
        new, why = _fix_sentence(sent, ctx)
        head = _HEADLINE.match(sent).group(1)
        if (why and first and why.startswith("self-test")
                and (_SELFTEST.search(head)
                     or (why.startswith(_SKEW_WHY) and _SKEW.search(head)))):
            # The finding's own headline is a false self-test claim (or a
            # "clock skew" headline the self-test date disproves): the chunk
            # is that finding. A self-test aside in another finding's lead
            # sentence (a battery finding citing "diagnostics ~94d old") is
            # rewritten in place instead.
            if log:
                log("infra-verify: chunk dropped (%s)" % why)
            return "", 1
        first = False
        if why:
            changed += 1
            if log:
                log("infra-verify: sentence fixed (%s)" % why)
            lead = re.match(r"\s*", sent).group(0)
            out.append((lead + new) if new else "")
        else:
            out.append(sent)
    if not changed:
        return chunk, 0
    return re.sub(r"[ \t]{2,}", " ", "".join(out)).strip(), changed


# --- 6. pending-reboot and kernel-drift claims --------------------------------
Q_REBOOT = "max by (nodename) (max_over_time(node_reboot_required[%s]))" % WINDOW
# Nodes whose reboot check ran cleanly all window and is fresh (timer: 30 min).
Q_REBOOT_OK = (
    "(min by (nodename) (min_over_time(node_reboot_required_check_success[%s])) == 1)"
    " and on (nodename) "
    "((time() - max by (nodename) (node_reboot_required_check_timestamp_seconds)) < 7200)"
    % WINDOW)
Q_UNAME = "max by (nodename, release) (node_uname_info)"
# Nodes whose kernel is held on purpose, and how to move it.
KERNEL_LOCKED_NODES = {
    "worker7": "ansible playbooks/node-gpu-kernel.yaml (P40 R580 driver lock)",
}
_REBOOT = re.compile(
    r"(?i)\breboot[ \t]+(?:is[ \t]+)?(?:pending|required|needed|outstanding|due)\b|"
    r"\bpending[ \t]+(?:a[ \t]+)?(?:reboot|restart)\b|"
    r"\b(?:needs?|requires?|requiring|awaiting|awaits|waiting[ \t]+(?:on|for))[ \t]+"
    r"(?:an?[ \t]+)?(?:(?:kernel|node|host)[ \t]+)?(?:reboot|restart)\b|"
    r"\bnot[ \t]+(?:yet[ \t]+)?rebooted\b|"
    r"\breboot[ \t]+(?:to|into)[ \t]+(?:pick[ \t]+up|load|activate|apply|run|the[ \t]+new)")
_REBOOT_ANY = re.compile(r"(?i)\breboot")
# [^\n], not [^.\n]: kernel versions carry dots (6.12.0-292.el10); the
# match runs per sentence anyway.
_DRIFT = re.compile(
    r"(?i)\b(?:kernels?|os|uname|release)\b[^\n]{0,60}?(?:\bdrift\w*|\bmismatch\w*|\bskew\w*|"
    r"\blag\w*|\bbehind\b|\bolder\b|\boutdated\b|\bdiffer\w*|\bout[ \t]+of[ \t]+(?:line|sync|step)|"
    r"\binconsistent\b|\bvs\b|\bversus\b|\bpeers?\b|\brest[ \t]+of\b)|"
    r"\bdrift\w*\b[^\n]{0,40}?\bkernel")
_LOCK_WORD = re.compile(r"(?i)versionlock|version[ \t]+lock|\bheld\b|\bpinned\b")
_NODEISH = re.compile(r"(?i)\b(?:master|worker)[ \t-]?\d+\b")


def _short(nodename):
    return (nodename or "").split(".")[0].strip().lower()


def _host_rx(name):
    return re.compile(r"(?i)(?<![\w-])" + re.escape(name) + r"(?![\w-])")


def _hosts_in(sentence, names):
    return [n for n in names if _host_rx(n).search(sentence)]


def _host_ctx(prom_url, series):
    """{"reboot": {node: 0|1}, "release": {host: kernel}, "fleet": set,
    "mode": fleet kernel}, or None with no label-capable source."""
    if series is None and not prom_url:
        return None
    ok = {_short(l.get("nodename")) for l, _v in _series(prom_url, Q_REBOOT_OK, series)}
    reboot = {}
    for labels, v in _series(prom_url, Q_REBOOT, series):
        n = _short(labels.get("nodename"))
        if n in ok:
            reboot[n] = int(v)
    release = {}
    for labels, _v in _series(prom_url, Q_UNAME, series):
        release[_short(labels.get("nodename"))] = labels.get("release", "")
    fleet = {n for n in reboot if release.get(n)}
    if not fleet:
        return None
    counts = {}
    for n in fleet:
        counts[release[n]] = counts.get(release[n], 0) + 1
    mode = max(sorted(counts), key=lambda r: counts[r])
    return {"reboot": reboot, "release": release, "fleet": fleet, "mode": mode}


def _needs_host_pass(chunk):
    return bool(_REBOOT.search(chunk) or _DRIFT.search(chunk))


def _lock_note(nodes):
    return "".join("; %s's kernel is held by a dnf versionlock, move it with %s"
                   % (n, KERNEL_LOCKED_NODES[n]) for n in nodes if n in KERNEL_LOCKED_NODES)


def _drift_text(nodes, h):
    return ", ".join("%s runs kernel %s" % (n, h["release"][n]) for n in nodes) + \
        " vs %s on the other nodes" % h["mode"]


def _host_fix(sent, h):
    """(new_sentence_or_"", reason) or (sent, None) to keep."""
    known = set(h["release"])
    named = _hosts_in(sent, known)
    unknown_nodes = [m.group(0) for m in _NODEISH.finditer(sent)
                     if _short(re.sub(r"[ \t-]", "", m.group(0))) not in known]
    if not named or unknown_nodes:
        return sent, None
    fleet_named = [n for n in named if n in h["fleet"]]
    if _REBOOT.search(sent) and not _CONDITIONAL.search(sent):
        if len(fleet_named) != len(named) or any(h["reboot"][n] for n in fleet_named):
            return sent, None
        drifted = sorted(n for n in fleet_named if h["release"][n] != h["mode"])
        if drifted:
            return ("[verified: %s; no reboot pending (node_reboot_required=0)%s]"
                    % (_drift_text(drifted, h), _lock_note(drifted))), \
                "no reboot pending (kernel drift kept)"
        return "", "no reboot pending"
    if _DRIFT.search(sent):
        if not fleet_named:
            return "", "drift off the node fleet is out of scope"
        drifted = sorted(n for n in fleet_named if h["release"][n] != h["mode"])
        if not drifted:
            return "", "named nodes run the fleet kernel"
        note = _lock_note(drifted)
        if note and not _LOCK_WORD.search(sent):
            return sent.rstrip() + " [verified%s]" % note, "versionlock note added"
    return sent, None


def _host_pass(chunk, ctx_fn, log):
    """(new_chunk, n_changed, reboot_contradicted). A dropped headline with
    nothing verified left drops the chunk."""
    if not _needs_host_pass(chunk):
        return chunk, 0, False
    h = ctx_fn()
    if not h:
        return chunk, 0, False
    out, changed, first, rebooted = [], 0, True, False
    for m in _SENT.finditer(chunk):
        sent = m.group(0)
        if not sent.strip():
            out.append(sent)
            continue
        if rebooted and _REBOOT_ANY.search(sent):
            # the "drain and reboot it" proposal for a reboot nobody needs
            changed += 1
            out.append("")
            continue
        new, why = _host_fix(sent, h)
        if why:
            changed += 1
            rebooted = rebooted or why.startswith("no reboot pending")
            if log:
                log("infra-verify: host sentence %s (%s)" % ("fixed" if new else "dropped", why))
            if first and not new:
                if log:
                    log("infra-verify: chunk dropped (%s)" % why)
                return "", changed, rebooted
            lead = re.match(r"\s*", sent).group(0)
            out.append((lead + new) if new else "")
        else:
            out.append(sent)
        first = False
    if not changed:
        return chunk, 0, False
    text = re.sub(r"[ \t]{2,}", " ", "".join(out)).strip()
    if not re.sub(r"[\s*_>#:-]|PROBLEM|RECHECK", "", text):
        return "", changed, rebooted
    return text, changed, rebooted


# --- 7. node-condition claims -------------------------------------------------
Q_NODE_COND = ("max by (node, condition, status) "
               "(max_over_time(kube_node_status_condition[%s]))" % WINDOW)
# "MemoryPressure=true", "`NvmeControllerFault` is True", "Ready: False". The
# name must be a condition kube-state-metrics actually exports (checked
# against live labels), so an arbitrary CamelCase word is never a claim.
_COND_CLAIM = re.compile(
    r"(?<![\w])[`'\"]?(?P<cond>[A-Z][a-z0-9]+(?:[A-Z][a-z0-9]*)+|Ready)[`'\"]?"
    r"[ \t]*(?:==|=|:|(?i:is|was|reads|set[ \t]+to))?[ \t]*[`'\"]?"
    r"(?P<status>(?i:true|false|unknown))\b")
_NODE_RANGE = re.compile(
    r"(?i)\b(?P<kind>master|worker)[ \t-]?(?P<a>\d+)[ \t]*[-–][ \t]*"
    r"(?:(?:master|worker)[ \t-]?)?(?P<b>\d+)\b")
_ALL_NODES = re.compile(r"(?i)\b(?:all|every|each)\b[^.\n]{0,30}?\bnodes?\b")


def _cond_nodes(sent, known):
    """Short node names a sentence is about, or None when it names a node
    Prometheus doesn't know (or none at all): such a sentence is KEPT."""
    named = set(_hosts_in(sent, known))
    for m in _NODE_RANGE.finditer(sent):
        a, b = int(m.group("a")), int(m.group("b"))
        if a < b <= a + 32:
            named.update("%s%d" % (m.group("kind").lower(), i) for i in range(a, b + 1))
    if _ALL_NODES.search(sent):
        named.update(known)
    tokens = {_short(re.sub(r"[ \t-]", "", m.group(0))) for m in _NODEISH.finditer(sent)}
    if not named or any(n not in known for n in named | tokens):
        return None
    return sorted(named)


def _needs_cond_pass(chunk):
    return bool(_COND_CLAIM.search(chunk))


def _cond_ctx(prom_url, series):
    """{(node, condition, status): max over the window}, or None."""
    if series is None and not prom_url:
        return None
    vals = {}
    for labels, v in _series(prom_url, Q_NODE_COND, series):
        vals[(_short(labels.get("node")), labels.get("condition", ""),
              labels.get("status", "").lower())] = v
    return vals or None


def _cond_fix(sent, c):
    """Reason string when every condition claim in the sentence is disproved
    for every named node, else None (keep)."""
    if _CONDITIONAL.search(sent):
        return None
    conds = {k[1] for k in c}
    claims = [(m.group("cond"), m.group("status").lower())
              for m in _COND_CLAIM.finditer(sent) if m.group("cond") in conds]
    if not claims:
        return None
    nodes = _cond_nodes(sent, {k[0] for k in c})
    if not nodes:
        return None
    for cond, status in claims:
        for n in nodes:
            v = c.get((n, cond, status))
            if v is None or v != 0:
                return None  # no series, or the condition did hold
    return "%s not held on %s in %s" % (
        ", ".join(sorted({"%s=%s" % cs for cs in claims})),
        "any named node" if len(nodes) > 1 else nodes[0], WINDOW)


def _cond_pass(chunk, ctx_fn, log):
    """(new_chunk, n_changed). A disproved headline drops the chunk."""
    if not _needs_cond_pass(chunk):
        return chunk, 0
    c = ctx_fn()
    if not c:
        return chunk, 0
    out, changed, first = [], 0, True
    for m in _SENT.finditer(chunk):
        sent = m.group(0)
        if not sent.strip():
            out.append(sent)
            continue
        why = _cond_fix(sent, c)
        if why:
            changed += 1
            if log:
                log("infra-verify: condition sentence dropped (%s)" % why)
            if first:
                if log:
                    log("infra-verify: chunk dropped (%s)" % why)
                return "", changed
            out.append("")
        else:
            out.append(sent)
        first = False
    if not changed:
        return chunk, 0
    return re.sub(r"[ \t]{2,}", " ", "".join(out)).strip(), changed


# --- 8. NVMe error-log claims -------------------------------------------------
NVME_WINDOW = "1d"
NVME_ERRLOG_GROWTH_MAX = 5  # entries per day per host; fleet 7d growth was 0-3
# Per host, not per device: a reboot can swap nvme0/nvme1, which makes a
# per-device delta read +46 on one drive and -46 on the other.
Q_NVME_GROWTH = ("sum by (instance) (smartctl_device_num_err_log_entries) - "
                 "sum by (instance) (smartctl_device_num_err_log_entries offset %s)"
                 % NVME_WINDOW)
Q_NVME_MEDIA = ("max by (instance) (max_over_time(smartctl_device_media_errors[%s]))"
                % NVME_WINDOW)
Q_NVME_CRIT = ("max by (instance) (max_over_time(smartctl_device_critical_warning[%s]))"
               % NVME_WINDOW)
_ERRLOG = re.compile(r"(?i)error[ \t_-]*log|err_log|error[ \t]+(?:log[ \t]+)?entries")
_NVME_SUBJ = re.compile(r"(?i)\bnvme\d*(?:n\d+)?\b|\bssds?\b|\bdrives?\b|\bdisks?\b|smart")
# A real drive fault named alongside the error log keeps the chunk.
_DRIVE_FAULT = re.compile(
    r"(?i)media[ \t_-]*err|critical[ \t_-]*warning|realloc|uncorrect|"
    r"available[ \t_-]*spare|percentage[ \t_-]*used|\bwear|smart[^.\n]{0,20}fail|"
    r"\bfail(?:ed|ing|ure)\b|read[ \t-]only|i/o[ \t]+error|controller[ \t]+(?:reset|fault)|"
    r"\btimeout|\baer\b|pcie")


def _first_sentence(chunk):
    return next((m.group(0) for m in _SENT.finditer(chunk) if m.group(0).strip()), "")


def _needs_nvme_pass(chunk):
    first = _first_sentence(chunk)
    return bool(_ERRLOG.search(first) and _NVME_SUBJ.search(first))


def _nvme_ctx(prom_url, series):
    """{"growth": {host: n}, "media": {host: n}, "crit": {host: n}}, or None."""
    if series is None and not prom_url:
        return None
    out = {}
    for key, expr in (("growth", Q_NVME_GROWTH), ("media", Q_NVME_MEDIA),
                      ("crit", Q_NVME_CRIT)):
        out[key] = {_short(l.get("instance")): v
                    for l, v in _series(prom_url, expr, series)
                    if _short(l.get("instance"))}
    return out if all(out.values()) else None


def _nvme_fix(chunk, n):
    """Reason string when the chunk's headline is an NVMe error-log claim and
    every host it names (every host when it names none) has zero media
    errors, no critical warning and a flat error-log count; else None."""
    if not _needs_nvme_pass(chunk) or _DRIVE_FAULT.search(chunk):
        return None
    first = _first_sentence(chunk)
    known = set(n["growth"])
    hosts = _hosts_in(first, sorted(known))
    if any(_short(re.sub(r"[ \t-]", "", m.group(0))) not in known
           for m in _NODEISH.finditer(first)):
        return None  # names a node smartctl doesn't report on
    for h in hosts or sorted(known | set(n["media"]) | set(n["crit"])):
        if (h not in n["growth"] or h not in n["media"] or h not in n["crit"]
                or n["media"][h] != 0 or n["crit"][h] != 0
                or n["growth"][h] > NVME_ERRLOG_GROWTH_MAX):
            return None
    return ("nvme error-log entries flat (<=%d/%s), 0 media errors, no critical "
            "warning on %s" % (NVME_ERRLOG_GROWTH_MAX, NVME_WINDOW,
                               ",".join(hosts) if hosts else "any host"))


# --- 9. benign temperature readings ------------------------------------------
TEMP_BENIGN_C = 60  # below every CPU/drive/inlet warning threshold in the rack
_TEMP_WORD = re.compile(r"(?i)\btemp\w*|thermal|\binlet\b|\bexhaust\b")
_TEMP_FIG = re.compile(
    r"(?i)(?<![\w.])(?P<n>\d{1,3}(?:\.\d+)?)[ \t]*(?:°|º|deg(?:rees)?[ \t]*)?C\b")
# A figure next to these words is a threshold, not a reading.
_TEMP_THRESH_AFTER = re.compile(r"(?i)^[^.\n;,()]{0,25}?(?:mark|threshold|limit|critical|warning|max|trip)")
_TEMP_THRESH_BEFORE = re.compile(
    r"(?i)(?:threshold|limit|critical|warning|max(?:imum)?|trip|tjmax|approach\w*|"
    r"toward|nearing|ceiling)[^.\n;,()]{0,20}$")
# A figure after these words is a change, not a level: "up 20 C in an hour".
_TEMP_DELTA_BEFORE = re.compile(r"(?i)(?:\bup|\brise|\brose|\brising|increase\w*|"
                                r"\bjump\w*|\bspike\w*|\+)[^.\n;,()]{0,8}$")
# OBSERVED faults only. "approaching its critical mark" is the model's own
# speculation (2026-12-18), not an event, so it is deliberately absent.
_TEMP_FAULT = re.compile(
    r"(?i)overheat|throttl|thermal[ \t]+(?:shutdown|trip|event|runaway)|"
    r"\bfail\w*|exceed\w*|\babove\b|\bover[ \t]+(?:the[ \t]+|its[ \t]+)?"
    r"(?:threshold|limit|critical|warning)|\bfans?\b[^.\n]{0,30}"
    r"(?:fail\w*|stopp\w*|stalled|\b0[ \t]*rpm|not[ \t]+spinning)|"
    r"realloc|uncorrect|predict\w*|degrad\w*|alarm")
_TAG = re.compile(r"(?i)^[\s*_>#-]*(?:PROBLEM|RECHECK)[*_]*:?[ \t]*")


def benign_temperature(chunk):
    """Reason string when a chunk's headline is a temperature reading and every
    reading in the chunk is below TEMP_BENIGN_C with no observed thermal fault:
    a normal reading is not something Robert can act on. No Prometheus: the
    figure being right does not make it a finding."""
    body = _TAG.sub("", chunk.lstrip())
    head = _HEADLINE.match(body.lstrip(" \t-*")).group(1)
    if not (_TEMP_WORD.search(head) and _TEMP_FIG.search(head)):
        return None
    if _TEMP_FAULT.search(body):
        return None
    readings = []
    for m in _TEMP_FIG.finditer(body):
        before, after = body[:m.start()], body[m.end():]
        if _TEMP_DELTA_BEFORE.search(before):
            return None
        if _TEMP_THRESH_AFTER.search(after) or _TEMP_THRESH_BEFORE.search(before):
            continue
        readings.append(float(m.group("n")))
    if not readings or max(readings) >= TEMP_BENIGN_C:
        return None
    return "temperature %.0fC below %dC, no thermal fault" % (max(readings), TEMP_BENIGN_C)


# --- 10. BMC status claims -----------------------------------------------------
# The rollups the DellIdrac* alert rules watch, plus the redundancy rollups.
BMC_STATUS_SEL = (
    '{__name__=~"globalSystemStatus|globalStorageStatus|processorDeviceStatus|'
    'physicalDiskComponentStatus|powerSupplyStatus|systemBIOSStatus|'
    'systemStateGlobalSystemStatus|systemStateChassisStatus|systemState(Memory|'
    'PowerSupply|ProcessorDevice|Temperature|Voltage|CoolingDevice|Amperage|'
    'Battery|ChassisIntrusion|CoolingUnit|PowerUnit)StatusCombined|'
    'systemState(PowerUnit|CoolingUnit)StatusRedundancy", job="' + BMC_JOB + '"}')
# label_replace keeps the rollups apart once *_over_time drops __name__.
_BMC_ROLLUP = ('%s by (component) (%s_over_time(label_replace(' + BMC_STATUS_SEL
               + ', "component", "$1", "__name__", "(.+)")[' + WINDOW + ':1m]))')
Q_BMC_MAX = _BMC_ROLLUP % ("max", "max")
Q_BMC_MIN = _BMC_ROLLUP % ("min", "min")
BMC_OK = 3  # ObjectStatusEnum ok; RedundancyStatusEnum full
BMC_MIN_COMPONENTS = 15  # 20 rollups answer on the storage host
_BMC_STATUS_SUBJ = re.compile(
    r"(?i)\bidrac\b|\bbmc\b|\bracadm\b|power[ \t-]*suppl|\bpsus?\b|\bchassis\b|"
    r"globalSystemStatus|globalStorageStatus|systemState\w*")
_BMC_BAD = re.compile(
    r"(?i)\bcritical\b|non-?recoverable|\bwarnings?\b|degraded|\bfault|\balerts?\b|"
    r"\bfail(?:ed|ure|ing)\b|redundan|"
    r"status\w*[`'\"]?[ \t]*(?:=|==|is|of|reads|reports|:)?[ \t]*[`'\"]?[3-6]\b")
# Things the rollups don't cover: never disproved by them.
_BMC_KEEP = re.compile(
    r"(?i)\bsel\b|event[ \t]+log|\baer\b|machine[ \t]+check|\bmce\b|pcie|realloc|"
    r"uncorrect|media[ \t_-]*err|\bsmart\b|\bdisks?\b|\bdrives?\b|predict\w*|"
    r"\bfans?\b[^.\n]{0,30}(?:rpm|stopp|stall|fail)|input[ \t]+(?:lost|loss|missing)|"
    r"unplugged|firmware")


def bmc_status_claim(chunk):
    """The chunk's headline sentence reports an iDRAC/BMC/PSU fault and names
    nothing the status rollups don't cover."""
    first = _TAG.sub("", _first_sentence(chunk).lstrip())
    return bool(_BMC_STATUS_SUBJ.search(first) and _BMC_BAD.search(first)
                and not _CONDITIONAL.search(first) and not _BMC_KEEP.search(chunk))


def _bmc_ctx(prom_url, series):
    """{"max": {component: v}, "min": {component: v}}, or None."""
    if series is None and not prom_url:
        return None
    return {k: {l.get("component"): v for l, v in _series(prom_url, expr, series)}
            for k, expr in (("max", Q_BMC_MAX), ("min", Q_BMC_MIN))}


def _bmc_fix(chunk, b):
    """Reason string when the chunk is a BMC fault claim and every rollup read
    ok/full for the whole window; else None."""
    if not b or not bmc_status_claim(chunk):
        return None
    hi, lo = b["max"], b["min"]
    if len(hi) < BMC_MIN_COMPONENTS or set(hi) != set(lo):
        return None
    if any(v != BMC_OK for v in list(hi.values()) + list(lo.values())):
        return None
    return ("every iDRAC status/redundancy rollup read %d (ok/full) over %s "
            "(%d rollups)" % (BMC_OK, WINDOW, len(hi)))


# --- 12. healthy-UPS findings --------------------------------------------------
Q_UPS_INDICATOR = "upsAdvBatteryReplaceIndicator"
Q_UPS_STATUS_MAX = "max_over_time(upsBasicOutputStatus[%s])" % WINDOW
Q_UPS_LOAD_MAX = "max_over_time(upsAdvOutputLoad[%s])" % WINDOW
Q_UPS_LAST_REPLACE = "upsBasicBatteryLastReplaceDate"
Q_UPS_CALIBRATION = "upsAdvTestCalibrationResults"
Q_UPS_CAPACITY = "upsAdvBatteryCapacity"
# Any UPS rule alert firing now (the apc-ups PrometheusRule: UPSOnBattery,
# UPSLowRuntime, UPSLowBattery, UPSBatteryReplace, UPSSelfTestFailed, ...) and
# the SNMP-target alerts that make the UPS unreadable.
Q_UPS_ALERTS = 'ALERTS{alertname=~"UPS.*|SnmpExporterApcUps.*",alertstate="firing"}'
UPS_CAPACITY_MIN = 95  # %; a fresh pack or a float charge reads 95-100
UPS_ONLINE = 2  # upsBasicOutputStatus onLine
CAL_QUIET = (1, 2)  # ok, invalidCalibration (never run); 3 = in progress
UPS_LOAD_MAX = 80  # the UPS high-load alert threshold
HEALTHY_RUNTIME_MIN = 10.0  # the UPSLowRuntime alert's 60000 ticks
BATTERY_MAX_AGE_DAYS = 5 * 365.25  # upper end of APC's 3-5 year battery life
_UPS_KEEP = re.compile(
    r"(?i)on[ \t-]+battery|outage|power[ \t]+loss|\bfail\w*|\bfault|alarm|firmware|"
    r"\bnmc\b|network[ \t]+management|spof|single[ \t]+point|cabl|outlet|\bcomm\w*|"
    r"unreachable|overload|overheat|temperature|\d[ \t]*°?[ \t]*C\b|"
    r"overdue|past[ \t]+(?:due|its|the|their)|expired|exceed|"
    r"needs?[ \t]+(?:a[ \t]+)?(?:new[ \t]+)?batter|"
    r"replace(?:ment)?[ \t]+(?:is[ \t]+)?(?:needed|required|now)|"
    r"load[ \t]+(?:is[ \t]+)?(?:high|above|over)|\bbypass|notready|offline|\breboot")


# "the 1500VA unit": a UPS named by its rating, with no "UPS" word.
_UPS_VA = re.compile(r"(?i)\b\d{3,5}[ \t]*va\b")
_SMALL = re.compile(r"(?i)\b(?:smaller|small|lesser)\b")
_LARGE = re.compile(r"(?i)\b(?:larger|large|bigger)\b")


def _needs_ups_health(chunk):
    first = _first_sentence(chunk)
    return bool((_UPS.search(first) or _UPS_VA.search(first))
                and not _UPS_KEEP.search(chunk) and not _NODEISH.search(chunk))


_CALIBRATION = re.compile(r"(?i)calibrat")


def _ups_health_ctx(prom_url, series, base):
    """The sentence ctx plus indicator / status / load / last-replace per UPS,
    or None when any of them is missing."""
    if not base or (series is None and not prom_url):
        return None
    h = dict(base)
    h["indicator"] = {l.get("target", ""): v
                      for l, v in _series(prom_url, Q_UPS_INDICATOR, series)}
    h["status_max"] = {l.get("target", ""): v
                       for l, v in _series(prom_url, Q_UPS_STATUS_MAX, series)}
    h["load_max"] = {l.get("target", ""): v
                     for l, v in _series(prom_url, Q_UPS_LOAD_MAX, series)}
    h["replaced"] = {l.get("target", ""): _parse_date(l.get(Q_UPS_LAST_REPLACE, ""))
                     for l, _v in _series(prom_url, Q_UPS_LAST_REPLACE, series)}
    h["calibration"] = {l.get("target", ""): v
                        for l, v in _series(prom_url, Q_UPS_CALIBRATION, series)}
    h["capacity"] = {l.get("target", ""): v
                     for l, v in _series(prom_url, Q_UPS_CAPACITY, series)}
    # Targets with a UPS alert firing; "*" when an alert names no target.
    h["alerting"] = {l.get("target") or "*"
                     for l, _v in _series(prom_url, Q_UPS_ALERTS, series)}
    return h


def _digits_in(target, text):
    d = _target_digits(target)
    return bool(d and re.search(r"(?<!\d)" + d + r"(?!\d)", text))


def _chunk_ups(chunk, h):
    """The UPSes a chunk is about (a sorted list), or [] when it can't tell.

    Named by the digits of the target ("1500", "UPS-3000", "1500VA"), then by
    size words ("smaller / larger rack UPS" with exactly two UPSes), then by a
    replace date the chunk cites. Naming is by chunk, not just the headline:
    a chunk that names both is about both and is dropped only when both are
    healthy (2026-12-21: a "smaller rack UPS" chunk, named by no digits, and
    whose cited date moved with the battery swap, matched no UPS and was kept
    while the equivalent 3000 chunk, with stable dates, was dropped)."""
    targets = sorted(h["dates"])
    named = [t for t in targets if _digits_in(t, chunk)]
    if not named and len(targets) == 2 and all(_target_digits(t) for t in targets):
        by_size = sorted(targets, key=lambda t: int(_target_digits(t)))
        if _SMALL.search(chunk):
            named.append(by_size[0])
        if _LARGE.search(chunk):
            named.append(by_size[1])
    if not named:
        cited = {_parse_date(d.group(1)) for d in _DATE_TXT.finditer(chunk)} - {None}
        named = [t for t in targets
                 if cited & {h["dates"].get(t), h["replaced"].get(t)} - {None}]
    return sorted(set(named))


def _ups_healthy_one(chunk, h, t):
    """True when UPS `t` is healthy on every signal."""
    today = h["today"]
    rec, replaced, tested = h["dates"].get(t), h["replaced"].get(t), h["tests"].get(t)
    return all((
        h["indicator"].get(t) == 1,  # PowerNet: 1 = noBatteryNeedsReplacing
        rec is not None and rec > today,
        replaced is not None and 0 <= (today - replaced).days <= BATTERY_MAX_AGE_DAYS,
        tested is not None and 0 <= (today - tested).days <= SELFTEST_STALE_DAYS,
        h["results"].get(t) == 1,
        h["status_max"].get(t) == UPS_ONLINE,  # no on-battery event in the window
        h["load_max"].get(t) is not None and h["load_max"][t] <= UPS_LOAD_MAX,
        h["runtime"].get(t, 0.0) >= HEALTHY_RUNTIME_MIN,
        h["capacity"].get(t) is not None and h["capacity"][t] >= UPS_CAPACITY_MIN,
        "*" not in h["alerting"] and t not in h["alerting"],
        not _CALIBRATION.search(chunk) or h["calibration"].get(t) in CAL_QUIET,
    ))


def _ups_healthy_fix(chunk, h):
    """Reason string when the chunk is about UPSes that are all healthy on
    every signal; else None."""
    if not h or not _needs_ups_health(chunk):
        return None
    named = _chunk_ups(chunk, h)
    if not named or not all(_ups_healthy_one(chunk, h, t) for t in named):
        return None
    today = h["today"]
    return "; ".join(
        "%s healthy: replace indicator 1, due %s, self-test passed %dd ago, "
        "online all %s, capacity %.0f%%, no UPS alert, runtime ~%.0f min%s" % (
            t, h["dates"][t].strftime("%Y-%m-%d"), (today - h["tests"][t]).days,
            WINDOW, h["capacity"][t], h["runtime"][t],
            ", calibration result %d" % h["calibration"][t]
            if _CALIBRATION.search(chunk) else "")
        for t in named)


# --- 13. deterministic re-check of battery-due findings ------------------------
_BATTERY_ITEM = re.compile(r"(?i)batter|replac")
_BATTERY_DUE = re.compile(
    r"(?i)overdue|past[ \t]+(?:due|its|the|their)|expired|"
    r"beyond[^.\n]{0,30}(?:life|interval)|"
    r"replace(?:ment)?[ \t]+(?:is[ \t]+)?(?:needed|required|due)|"
    r"needs?[ \t]+(?:a[ \t]+)?(?:new[ \t]+)?batter")


def recheck_verdict(text, series=None, today=None):
    """Deterministic re-check of one battery-due finding: "present", "cleared",
    or None when Prometheus can't tell and the agent is asked instead."""
    try:
        text = text or ""
        if not (_UPS.search(text) and _BATTERY_ITEM.search(text)
                and _BATTERY_DUE.search(text)):
            return None
        prom_url = os.environ.get("PROM_URL", "").rstrip("/")
        if series is None and not prom_url:
            return None
        import datetime
        today = today or datetime.date.today()
        dates = {l.get("target", ""): _parse_date(l.get(Q_REPLACE_DATE, ""))
                 for l, _v in _series(prom_url, Q_REPLACE_DATE, series)}
        replaced = {l.get("target", ""): _parse_date(l.get(Q_UPS_LAST_REPLACE, ""))
                    for l, _v in _series(prom_url, Q_UPS_LAST_REPLACE, series)}
        indicator = {l.get("target", ""): v
                     for l, v in _series(prom_url, Q_UPS_INDICATOR, series)}
        named = [t for t in sorted(dates) if _digits_in(t, text)]
        if not named:
            cited = {_parse_date(d.group(1)) for d in _DATE_TXT.finditer(text)} - {None}
            named = [t for t in sorted(dates)
                     if cited & {dates.get(t), replaced.get(t)} - {None}]
        if not named or any(dates.get(t) is None or t not in indicator for t in named):
            return None

        def due(t):
            r = replaced.get(t)
            return (dates[t] < today or indicator[t] == 2
                    or (r is not None and (today - r).days > BATTERY_MAX_AGE_DAYS))
        if all(due(t) for t in named):
            return "present"
        if not any(due(t) for t in named):
            return "cleared"
        return None
    except Exception:  # noqa: BLE001 -- unknown, let the agent answer
        return None


def verify(body, log=None, query=None, series=None, today=None):
    """Drop chunks Prometheus positively contradicts (plus the fix chunk that
    follows each). Anything unconfirmed, and any failure, leaves the body
    UNCHANGED."""
    try:
        prom_url = os.environ.get("PROM_URL", "").rstrip("/")
        if not prom_url and query is None:
            return body
        chunks = longhorn_verify._split_chunks(body)
        if not any(_is_claim_any(c) or _needs_sentence_pass(c) or _needs_host_pass(c)
                   or _needs_cond_pass(c) or _needs_nvme_pass(c) or benign_temperature(c)
                   or bmc_status_claim(c) or _needs_ups_health(c)
                   or _headline_family_gap(c)
                   for c in chunks):
            return body
        q = _q(prom_url, query)
        cache = {}

        def cached(key, fn):
            if key not in cache:
                try:
                    cache[key] = fn()
                except Exception as e:  # noqa: BLE001 -- any failure: don't confirm
                    if log:
                        log("infra-verify: prometheus query failed (%s) -- "
                            "not confirmed" % e)
                    cache[key] = False
            return cache[key]

        # UPS labels + values for the sentence pass and section 12.
        def ctx_fn():
            def build():
                if series is None and not prom_url:
                    return None  # no label-capable source: keep every sentence
                import datetime
                dates, runtime = {}, {}
                for labels, _v in _series(prom_url, Q_REPLACE_DATE, series):
                    dates[labels.get("target", "")] = _parse_date(
                        labels.get("upsAdvBatteryRecommendedReplaceDate", ""))
                for labels, v in _series(prom_url, Q_RUNTIME, series):
                    runtime[labels.get("target", "")] = v / 6000.0
                tests, results = {}, {}
                try:
                    for labels, _v in _series(prom_url, Q_TEST_DATE, series):
                        tests[labels.get("target", "")] = _parse_date(
                            labels.get(Q_TEST_DATE, ""))
                    for labels, v in _series(prom_url, Q_TEST_RESULT, series):
                        results[labels.get("target", "")] = int(v)
                except Exception as e:  # noqa: BLE001 -- self-test checks off only
                    tests, results = {}, {}
                    if log:
                        log("infra-verify: self-test series failed (%s) -- "
                            "self-test claims not checked" % e)
                if log:
                    log("infra-verify: replace dates=%d runtime series=%d "
                        "self-test dates=%d" % (len(dates), len(runtime), len(tests)))
                return {"dates": dates, "runtime": runtime, "tests": tests,
                        "results": results, "today": today or datetime.date.today()}
            return cached("sentence-ctx", build) or None

        def contradicted(chunk):
            # 5. headline is a by-design missing BMC (no Prometheus needed)
            first = next((m.group(0) for m in _SENT.finditer(chunk)
                          if m.group(0).strip()), "")
            if is_no_bmc_by_design(first):
                return "no-bmc-by-design"
            # 9. a normal temperature reading (no Prometheus needed)
            why = benign_temperature(chunk)
            if why:
                if log:
                    log("infra-verify: chunk dropped (%s)" % why)
                return "benign-temperature"
            # 8. NVMe error-log entries with no drive fault behind them
            if _needs_nvme_pass(chunk):
                def nvme_build():
                    n = _nvme_ctx(prom_url, series)
                    if log:
                        log("infra-verify: nvme hosts=%d" % (len(n["growth"]) if n else 0))
                    return n
                n = cached("nvme-ctx", nvme_build)
                why = _nvme_fix(chunk, n) if n else None
                if why:
                    if log:
                        log("infra-verify: chunk dropped (%s)" % why)
                    return "nvme-errlog"
            # 10. iDRAC fault claimed while every rollup read ok/full
            if bmc_status_claim(chunk):
                def bmc_build():
                    b = _bmc_ctx(prom_url, series)
                    if log:
                        log("infra-verify: bmc rollups=%d" % (len(b["max"]) if b else 0))
                    return b
                why = _bmc_fix(chunk, cached("bmc-ctx", bmc_build))
                if why:
                    if log:
                        log("infra-verify: chunk dropped (%s)" % why)
                    return "bmc-status-ok"
            # 12. a finding about one UPS that is healthy on every signal
            if _needs_ups_health(chunk):
                h = cached("ups-health", lambda: _ups_health_ctx(prom_url, series, ctx_fn()))
                why = _ups_healthy_fix(chunk, h)
                if why:
                    if log:
                        log("infra-verify: chunk dropped (%s)" % why)
                    return "ups-healthy"
            # 1. missing-metrics claim. By-design no-BMC sentences don't count:
            # the sentence pass removes them in place, so the rest survives.
            claim = "".join(m.group(0) for m in _SENT.finditer(chunk)
                            if not is_no_bmc_by_design(m.group(0)))
            if is_missing_metrics_claim(claim):
                need_ups = bool(_UPS.search(claim))
                need_bmc = bool(_BMC.search(claim))
                if not need_ups and not need_bmc:  # generic SNMP/exporter claim
                    need_ups = need_bmc = True
                ok = True
                if need_ups:
                    ok = ok and cached("ups", lambda: ups_metrics_present(q, log))
                if need_bmc:
                    ok = ok and cached("bmc", lambda: bmc_metrics_present(q, log))
                if ok:
                    return "missing-metrics"
            # 14. headline claims named BMC metric families are not exported
            families = _headline_family_gap(chunk)
            if families and cached("bmc-family:" + ",".join(families),
                                   lambda: bmc_families_present(q, families, log)):
                return "bmc-family-present"
            # 2. rule-threshold state claims: contradicted only if EVERY kind
            # the chunk makes is positively disproved.
            kinds = state_claim_kinds(chunk)
            if kinds:
                def disproved(kind):
                    expr = next(e for n, _, e in _STATE_CLAIMS if n == kind)
                    expr = expr % tuple([WINDOW] * expr.count("%s"))

                    def probe():
                        exist = all(_count(q, "count(%s)" % m) >= 1
                                    for m in _STATE_BASE[kind])
                        met = _count(q, expr)
                        if log:
                            log("infra-verify: %s claim: series_exist=%s "
                                "condition_met_in_%s=%d" % (kind, exist, WINDOW, met))
                        return exist and met == 0
                    return cached("state:" + kind, probe)
                if all(disproved(k) for k in kinds):
                    return "state:" + "+".join(kinds)
            return None

        kept, dropped, prev_dropped, reasons = [], 0, False, []
        for c in chunks:
            why = contradicted(c)
            if why:
                dropped += 1
                prev_dropped = True
                reasons.append(why)
                continue
            if prev_dropped and cilium_verify._FIX_LEAD.match(c):
                dropped += 1
                continue
            kept.append(c)
            prev_dropped = False
        if dropped and log:
            log("infra-verify: dropped %d claim/fix chunk(s) contradicted by live "
                "Prometheus series (%s)" % (dropped, ", ".join(sorted(set(reasons)))))

        # Sentence-level pass over the surviving chunks (semantics + units).
        def host_ctx_fn():
            def build():
                h = _host_ctx(prom_url, series)
                if log:
                    log("infra-verify: reboot-checked nodes=%d kernels=%d"
                        % (len(h["fleet"]) if h else 0, len(h["release"]) if h else 0))
                return h
            return cached("host-ctx", build) or None

        def cond_ctx_fn():
            def build():
                c = _cond_ctx(prom_url, series)
                if log:
                    log("infra-verify: node-condition series=%d" % (len(c) if c else 0))
                return c
            return cached("cond-ctx", build) or None

        fixed_total, final, prev_gone, prev_reboot = 0, [], False, False
        for c in kept:
            if prev_gone and cilium_verify._FIX_LEAD.match(c):
                fixed_total += 1
                continue
            if prev_reboot and cilium_verify._FIX_LEAD.match(c) and _REBOOT_ANY.search(c):
                fixed_total += 1
                continue
            c0, n0 = _cond_pass(c, cond_ctx_fn, log)
            if not c0.strip():
                fixed_total += n0
                prev_gone = True
                continue
            c1, n1, prev_reboot = _host_pass(c0, host_ctx_fn, log)
            n1 += n0
            if not c1.strip():
                fixed_total += n1
                prev_gone = True
                continue
            c2, n = _sentence_pass(c1, ctx_fn, log)
            n += n1
            fixed_total += n
            prev_gone = bool(n) and not c2.strip()
            if c2.strip():
                final.append(c2)
        if fixed_total and log:
            log("infra-verify: fixed %d sentence(s) contradicted by live UPS / "
                "node series (semantics/units/reboot/conditions)" % fixed_total)
        if not dropped and not fixed_total:
            return body
        return "\n\n".join(final).rstrip()
    except Exception as e:  # noqa: BLE001
        if log:
            log("infra-verify: verify failed (%s) -- passing body through "
                "unchanged" % e)
        return body
