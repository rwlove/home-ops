#!/usr/bin/env python3
"""Transient-finding recheck for triage_run (local-cron).

A triage sweep sometimes catches a problem mid-flight: a rollout still rolling,
a pod restarting, one failed Job, an alert that only just started firing. Mailed
straight away, most of those are gone by the time Rob reads them, and a mail he
can't act on is a false positive. kagent has no scheduler, so the RUNNER does the
waiting:

  1. The CONTRACT (CONTRACT_TAIL below, appended only when the recheck is on)
     lets the agent put a suspected-transient item under a separate `RECHECK:`
     tag instead of `PROBLEM:`, each item as `- [key] description + fix`.
  2. split() pulls that section out of the reply. The PROBLEM part goes through
     the normal gate unchanged.
  3. Each item is recorded as `flagged` on a per-agent memory-mcp entity
     (`triage-recheck-<agent>`), so the history survives the stateless pod.
  4. The runner sleeps RECHECK_DELAY_SECONDS, then asks the agent (fresh
     session) to re-check ONLY those items: `[key] STILL PRESENT` / `[key] CLEARED`.
  5. Only STILL PRESENT items are mailed. CLEARED and unanswered ones are
     recorded and stay silent; the next sweep covers a real problem.
  6. Recurrence: an item flagged RECURRENCE_THRESHOLD times (default 3) without
     being mailed, within RECURRENCE_DAYS (default 7), is mailed as a recurring
     transient without waiting. A flap is a real problem
     (feedback_alert_only_on_sustained_not_transient). Mailing resets the count.

Everything here fails toward the old behaviour: if memory-mcp is unreachable the
recurrence count is unknown (treated as zero) and the recheck still runs.

Keys: the agent's `[key]` when it matches _KEY_RE, otherwise a hash of the
description with digits and punctuation removed (so "3 restarts" and
"4 restarts" match). The key only goes to memory-mcp (in-cluster, Internal tier)
and the agent; it never reaches the mail body.

Stdlib only. Tests: `cd resources && PYTHONPATH=. python3 -m unittest test_recheck`.
"""
import datetime
import hashlib
import json
import re

ENTITY_PREFIX = "triage-recheck-"
MAX_ITEMS = 5
MAX_DESC = 400

CONTRACT_TAIL = (
    "\nTRANSIENT ITEMS: if a problem may clear on its own within minutes — a "
    "rollout or restart in progress, a single failed run, a pod not yet Ready, "
    "an alert that started firing in the last few minutes — do NOT put it under "
    "PROBLEM:. List it after the problems (or alone, if there are none) under a "
    "line that is exactly  RECHECK:  with one item per line as  "
    "- [key] what you saw and the fix you would propose  where key is a short "
    "identifier such as namespace/kind/name/condition (letters, digits, . / _ : - "
    "only). The runner re-checks these later and mails only the ones that persist. "
    "Anything that has clearly persisted (hours of history, repeated failures) "
    "belongs under PROBLEM:, not RECHECK:.\n"
)

RECHECK_PROMPT = (
    "RE-CHECK. About {minutes} minutes ago a sweep flagged the items below as "
    "possibly transient. Using your read-only tools, check ONLY these items "
    "against live data now; do not look for anything else and do not ask any "
    "question. Reply in English with exactly one line per item and nothing else:\n"
    "[key] STILL PRESENT\n"
    "or\n"
    "[key] CLEARED\n"
    "Write STILL PRESENT only if a tool result you read now shows the problem; "
    "write CLEARED if it does not. Copy each key exactly, brackets included.\n\n"
    "Items:\n{items}\n"
)

# Upper-case and followed by a colon or end of line, as the contract asks, so
# prose like "recheck the PVC later" is never a section start.
_RECHECK_TAG = re.compile(r"^[ \t>*_#`.\-]*RECHECK[*_`]*[ \t]*(?::|$)[*_`]*[ \t]*(.*)$")
_PROBLEM_TAG = re.compile(r"(?i)^[ \t>*_#`.\-]*(?:ALL[ \t]+CLEAR|PROBLEM|URGENT|FYI|ISSUE)\b")
_BULLET = re.compile(r"^[ \t]*(?:[-*]|\d+[.)])[ \t]+(.*\S)")
_KEY_RE = re.compile(r"^\[([A-Za-z0-9][A-Za-z0-9./_:-]{1,79})\][ \t]*[:—–-]?[ \t]*(.*)$")
_NONE = re.compile(r"(?i)^[ \t*_`]*(?:none|n/?a|nothing)\b")


def _auto_key(desc):
    norm = " ".join(re.sub(r"[^a-z]+", " ", desc.lower()).split()[:12])
    return "auto-" + hashlib.sha1(norm.encode()).hexdigest()[:10]


def _item(raw):
    raw = raw.strip()
    m = _KEY_RE.match(raw)
    if m and m.group(2).strip():
        key, desc = m.group(1), m.group(2).strip()
    else:
        key, desc = None, raw
    desc = desc[:MAX_DESC]
    return {"key": key or _auto_key(desc), "desc": desc}


def split(text):
    """Return (problem_text, items).

    problem_text is the reply with the RECHECK section removed (a later
    PROBLEM-class tag line ends the section). items is a list of
    {"key", "desc"}, deduplicated by key, at most MAX_ITEMS."""
    keep, section, in_rc = [], [], False
    for line in (text or "").split("\n"):
        m = _RECHECK_TAG.match(line)
        if m:
            in_rc = True
            rest = m.group(1).strip()
            if rest and not _NONE.match(rest):
                section.append("- " + rest)
            continue
        if in_rc and _PROBLEM_TAG.match(line):
            in_rc = False
        (section if in_rc else keep).append(line)

    raws = []
    for line in section:
        b = _BULLET.match(line)
        if b:
            raws.append(b.group(1))
        elif line.strip() and raws and not _NONE.match(line):
            raws[-1] += " " + line.strip()
    items, seen = [], set()
    for raw in raws:
        if _NONE.match(raw):
            continue
        it = _item(raw)
        if it["key"] in seen:
            continue
        seen.add(it["key"])
        items.append(it)
        if len(items) >= MAX_ITEMS:
            break
    return "\n".join(keep).strip(), items


def recheck_prompt(items, minutes):
    return RECHECK_PROMPT.format(
        minutes=minutes,
        items="\n".join("- [%s] %s" % (i["key"], i["desc"]) for i in items))


def parse_verdicts(text, items):
    """Map key -> "present" | "cleared" | None (no usable answer)."""
    out = {}
    for it in items:
        m = re.search(r"\[\s*%s\s*\][^\n]*?\b(STILL[ \t]+PRESENT|CLEARED)\b"
                      % re.escape(it["key"]), text or "", re.IGNORECASE)
        out[it["key"]] = (None if not m else
                          "cleared" if m.group(1).upper() == "CLEARED" else "present")
    return out


def entity_name(agent_name):
    return ENTITY_PREFIX + re.sub(r"[^a-z0-9-]+", "-", agent_name.lower()).strip("-")


def event(key, kind, run, now=None):
    now = now or datetime.datetime.now(datetime.timezone.utc)
    return json.dumps({"key": key, "event": kind, "run": run,
                       "at": now.isoformat(timespec="seconds")}, sort_keys=True)


def prior_flags(history, key, run, days, now=None):
    """Distinct earlier runs that flagged `key` within `days` and were not
    followed by a mail for it (a `present` or `recurring` event resets the
    count). None when history is None (unknown)."""
    if history is None:
        return None
    now = now or datetime.datetime.now(datetime.timezone.utc)
    cutoff = now - datetime.timedelta(days=days)
    runs = set()
    for content in history:
        try:
            ev = json.loads(content)
            at = datetime.datetime.fromisoformat(ev["at"])
        except (ValueError, TypeError, KeyError):
            continue
        if ev.get("key") != key or at < cutoff:
            continue
        if ev.get("event") in ("present", "recurring"):
            runs.clear()
        elif ev.get("event") == "flagged" and ev.get("run") != run:
            runs.add(ev.get("run"))
    return len(runs)


def run_id(now=None):
    """One id per scheduled run. Hour resolution, so a same-hour Job retry is
    not counted twice; the 6h/daily/weekly crons never share an hour."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    return now.strftime("%Y-%m-%dT%H")
