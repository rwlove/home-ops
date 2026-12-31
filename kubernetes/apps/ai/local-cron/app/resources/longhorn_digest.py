#!/usr/bin/env python3
"""Runner-side Longhorn backup-recency digest for the storage-triage sweep.

Opt-in (LONGHORN_BACKUP_DIGEST=true, set only on cronjob-storage-triage.yaml).
The sweep used to have the agent list every Backup CR cluster-wide (~156 KB
and growing) to judge recency, which -- with the all-pods and API-resource
listings -- overflowed the strong tier's 131072-token window
(TRIAGE_RESULT=overflow, #16680). The runner's ServiceAccount can already read
volumes/backups/recurringjobs, so the recency math is done HERE and the agent
is handed one short table instead (a few KB, one line per exceptional volume).

Reuses longhorn_verify's cadence heuristic (1.5x the fastest backup-task
RecurringJob covering the volume's recurring-job-group labels) so the digest
and the post-hoc suppress_confirmed() backstop can never disagree.

FAIL-SAFE: any API/RBAC/parse failure returns None; the caller then tells the
agent to check single volumes itself and never list all Backups. A verdict is
only "CURRENT" when positively computed; everything else is surfaced.

Stdlib only.
"""
import datetime

import longhorn_verify as lv


def _groups(labels):
    return [k.rsplit("/", 1)[1] for k, v in (labels or {}).items()
            if k.startswith("recurring-job-group.longhorn.io/") and v == "enabled"]


def classify(vol, group_intervals, now, last_backup_fallback=None):
    """-> (verdict, age_days|None, threshold_days|None). Verdicts: CURRENT,
    STALE, NO-BACKUP, NOT-YET-DUE (no backup yet, but the volume is younger
    than its limit, so its first scheduled backup hasn't come round),
    NO-SCHEDULE (no backup-task job covers its groups)."""
    at = (vol.get("status") or {}).get("lastBackupAt")
    if not at and last_backup_fallback:
        try:
            at, _ = last_backup_fallback(vol["metadata"]["name"])
        except Exception:  # noqa: BLE001 -- unknown stays "NO-BACKUP"
            at = None
    intervals = [group_intervals[g] for g in _groups(vol["metadata"].get("labels"))
                 if g in group_intervals]
    threshold = 1.5 * min(intervals) if intervals else None
    if not at:
        if lv.first_backup_not_yet_due(vol, threshold, now):
            return "NOT-YET-DUE", None, threshold
        return "NO-BACKUP", None, threshold
    try:
        age = (now - lv._parse_rfc3339(at)).total_seconds() / 86400.0
    except ValueError:
        return "NO-BACKUP", None, threshold
    if threshold is None:
        return "NO-SCHEDULE", age, None
    return ("CURRENT" if age <= threshold else "STALE"), age, threshold


def build_digest(volumes, group_intervals, now, last_backup_fallback=None):
    """Pure: Volume CR items -> the digest text."""
    current, pending, rows = [], [], []
    for v in sorted(volumes, key=lambda x: x["metadata"]["name"]):
        name = v["metadata"]["name"]
        verdict, age, thr = classify(v, group_intervals, now, last_backup_fallback)
        if verdict == "CURRENT":
            current.append("%s(%.1fd)" % (name, age))
            continue
        if verdict == "NOT-YET-DUE":
            pending.append(name)
            continue
        st = v.get("status") or {}
        k8s = st.get("kubernetesStatus") or {}
        rows.append("- %s: %s; last backup %s (limit %s); state=%s robustness=%s "
                    "pv=%s workloads=%d; groups=%s" % (
                        name, verdict,
                        "%.1fd ago" % age if age is not None else "never",
                        "%.1fd" % thr if thr is not None else "n/a",
                        st.get("state") or "?", st.get("robustness") or "?",
                        k8s.get("pvStatus") or "none",
                        len(k8s.get("workloadsStatus") or []),
                        ",".join(_groups(v["metadata"].get("labels"))) or "none"))
    out = ["LONGHORN BACKUP RECENCY (computed for you from Volume + RecurringJob "
           "CRs; limit = 1.5x the fastest backup-job cadence covering the "
           "volume). %d volumes: %d CURRENT, %d NOT-YET-DUE, %d need attention. "
           "Do NOT list Backup CRs or Volumes yourself for recency -- this table "
           "is the ground truth." % (len(volumes), len(current), len(pending),
                                     len(rows))]
    out += rows if rows else ["No volume has a stale or missing backup."]
    if current:
        out.append("CURRENT (not findings, even if detached or PV-absent): "
                   + ", ".join(current))
    if pending:
        out.append("NOT-YET-DUE (new volumes, younger than their backup limit; "
                   "the first scheduled backup has not run yet -- not findings, "
                   "and a new volume is not evidence of lost data): "
                   + ", ".join(pending))
    return "\n".join(out)


FALLBACK = ("LONGHORN BACKUP RECENCY: the runner could not compute the table. "
            "Check at most the specific volumes you suspect, one get each "
            "(status.lastBackupAt); NEVER list all Backup CRs or all Volumes "
            "cluster-wide -- the output overflows your context window.")


def digest_text(log=None):
    """Runner entry point: the digest, or FALLBACK on any failure."""
    try:
        intervals = lv._backup_task_group_intervals()
        vols = lv._get(lv._API + "/volumes", timeout=15).get("items", [])
        if not vols:
            raise ValueError("no volumes returned")
        now = datetime.datetime.now(datetime.timezone.utc)
        text = build_digest(vols, intervals, now, lv._last_backup_at)
        if log:
            log("longhorn-digest: %d volumes, %d bytes" % (len(vols), len(text)))
        return text
    except Exception as e:  # noqa: BLE001
        if log:
            log("longhorn-digest: unavailable (%s) -- fallback instruction" % e)
        return FALLBACK
