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
  4. The runner sleeps RECHECK_DELAY_SECONDS, then re-checks. With HA_VERIFY on,
     an item naming HA entities is answered from live HA state first
     (ha_verify.recheck_verdict); with INFRA_VERIFY on, a UPS battery-due
     item is answered from Prometheus (infra_verify.recheck_verdict). An item that names
     a Prometheus alert (`<namespace>/<AlertName>`, or an alert name anywhere in
     its description) is answered from live ALERTS (item_verdict), with
     instances Alertmanager silences or inhibits counted as acknowledged
     (ALERTMANAGER_URL; a "silenced" verdict is not mailed); only the
     rest go back to the agent (fresh session): `[key] STILL PRESENT` / `[key] CLEARED`. An LLM re-diagnosis of a
     named alert read broad logs and overflowed the model's context
     (2026-12-06), so the deterministic path comes first.
  5. Only STILL PRESENT items are mailed. CLEARED and unanswered ones are
     recorded and stay silent; the next sweep covers a real problem (fail
     CLOSED, 2026-12-13: "don't force mails"). PROBLEM items are re-checked
     the same way (problem_items, 2026-12-11), and an unanswered one is no
     longer mailed as "not re-confirmed". The mail is one flat list, with no
     section headers.
  6. Recurrence: an item flagged RECURRENCE_THRESHOLD times (default 3) without
     being mailed, within RECURRENCE_DAYS (default 7), is a recurring item. It
     is NOT a mail trigger by itself: it takes the same wait and re-check, and
     only a STILL PRESENT verdict mails it, with an inline recurring marker. A
     recurring item that cleared or was inconclusive is not mailed; the
     recurrence is recorded (a `recurrence` event) and the count keeps
     growing. Only a mailed outcome resets it.

A PROBLEM bullet naming the same alert as a RECHECK item is dropped
(drop_rechecked): the recheck decides whether that alert is mailed.

If memory-mcp is unreachable the recurrence count is unknown (treated as zero)
and the recheck still runs.

Keys: the agent's `[key]` when it matches _KEY_RE, otherwise a hash of the
description with digits and punctuation removed (so "3 restarts" and
"4 restarts" match). The key only goes to memory-mcp (in-cluster, Internal tier)
and the agent; it never reaches the mail body.

Auditability (2026-12-21): a record that holds only an opaque `auto-<hash>` key
can't be read back ("what was this?"). When RECHECK_SUMMARY_CHARS > 0 each
event also carries `summary` (the first N characters of the finding, scrubbed
of internal addresses) and, for an auto key, a readable `slug`. Matching still
uses `key` alone, so recurrence counts are unchanged. Off by default: the
records are Internal tier, and a triage whose findings can name Restricted
apps (storage, smart-home: media-library volumes and players) must not copy
finding text into them, so only a cron that sets it (infra) writes summaries.

Stdlib only. Tests: `cd resources && PYTHONPATH=. python3 -m unittest test_recheck`.
"""
import datetime
import hashlib
import json
import re

import longhorn_verify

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
    "RE-CHECK. About {minutes} minutes ago a sweep flagged the items below. "
    "Using your read-only tools, check ONLY these items "
    "against live data now; do not look for anything else and do not ask any "
    "question. Reply in English with exactly one line per item and nothing else:\n"
    "[key] STILL PRESENT\n"
    "or\n"
    "[key] CLEARED\n"
    "Write STILL PRESENT only if a tool result you read now shows the problem; "
    "write CLEARED if it does not. Copy each key exactly, brackets included. "
    "Prefer one status query per item (alert, metric or resource status); do not "
    "read pod logs unless nothing else can answer, and use at most {calls} tool "
    "calls in total.\n\n"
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


# The protocol tag that leads a reply ("PROBLEM:", "**PROBLEM:**"). It is for
# the gate, not the reader, so it never reaches the mail.
_LEAD_TAG = re.compile(
    r"\A\s*[>*_#`.\-]*[ \t]*(?:PROBLEM|URGENT|FYI|ISSUE)S?\b[*_`]*[ \t]*"
    r"(?::|(?=\n)|\Z)[*_`]*[ \t]*", re.IGNORECASE)
_BULLET_LEAD = re.compile(r"^[ \t]*(?:[-*]|\d+[.)])[ \t]+")


def strip_tag(body):
    """The body without its leading protocol tag (the rest of that line is
    kept: "PROBLEM: x is down" -> "x is down")."""
    return _LEAD_TAG.sub("", body or "", count=1).strip()


# The agent's own "recheck in 15 min" / "re-check in 15m" note. Every mailed
# item has already been re-checked by the runner, so in the mail the note is
# stale and reads as an instruction to Rob (2026-12-20 06:18: a camera confirmed
# down 15 min earlier still said "recheck in 15 min").
_STALE_RECHECK = re.compile(
    r"(?i)[ \t]*[;,.:\u2014-]*[ \t]*\bre-?check(?:[ \t]+again)?[ \t]+in[ \t]+"
    r"(?:~|about[ \t]+)?\d+[ \t]*(?:m|mins?|minutes?)\b(?:\.(?=\s*\Z))?")


def drop_stale_recheck_note(text):
    """text without the agent's "recheck in N min" note (kept if that is all
    there is, so an item never mails empty)."""
    out = _STALE_RECHECK.sub("", text or "").rstrip()
    return out if out.strip(" \t;,.:-*_`") else (text or "")


def as_bullet(text):
    """One mail list item: a leading "- ", continuation lines indented so
    markdown keeps them inside the item."""
    lines = [l for l in (text or "").strip().split("\n") if l.strip()]
    if not lines:
        return ""
    first = _BULLET_LEAD.sub("", lines[0], count=1)
    rest = ["  " + l.strip() for l in lines[1:]]
    return "\n".join(["- " + first.strip()] + rest)


def problem_items(body):
    """Turn a gated PROBLEM body into re-check items, one per finding chunk:
    {"key", "desc" (one line, for the re-check prompt), "text" (the chunk as
    gated, for the mail), "origin": "problem"}. Deduplicated by key.
    A model that repeats the tag on every finding ("PROBLEM: a\n\nPROBLEM: b")
    gets it stripped from each chunk, not only the first (2026-12-13 mail)."""
    items, seen = [], set()
    for chunk in longhorn_verify._split_chunks(strip_tag(body)):
        chunk = strip_tag(_BULLET_LEAD.sub("", chunk, count=1))
        desc = _BULLET_LEAD.sub("", " ".join(chunk.split()), count=1)[:MAX_DESC]
        if not desc:
            continue
        key = _auto_key(desc)
        if key in seen:
            continue
        seen.add(key)
        items.append({"key": key, "desc": desc, "text": chunk,
                      "origin": "problem"})
    return items


def recheck_prompt(items, minutes):
    return RECHECK_PROMPT.format(
        minutes=minutes, calls=min(12, max(6, 2 * len(items))),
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


# `<namespace>/<AlertName>` at the start of an item, optionally with an instance
# suffix the agent appended (`databases/LastFailedArchiveTime-nocodb`). Alert
# names are CamelCase, so `demo/deploy/app-b` is not one.
_ALERT_REF = re.compile(
    r"^[ \t*_`\[]*(?P<ns>[a-z0-9][a-z0-9-]{0,62})/(?P<name>[A-Z][A-Za-z0-9]{5,})"
    r"(?:-(?P<suffix>[A-Za-z0-9][A-Za-z0-9.-]*?))?(?=[\s:*_`\]),(]|$)")


def alert_ref(item):
    """(namespace, AlertName, suffix-or-None) named by the item, or None."""
    for text in (item.get("key", ""), item.get("desc", "")):
        m = _ALERT_REF.match(text or "")
        if m:
            return m.group("ns"), m.group("name"), m.group("suffix")
    return None


def alert_verdict(ref, query, live=None):
    """Answer a named alert from live ALERTS. `query(expr)` returns a list of
    (labels, value). "present" / "cleared", or None when this can't tell (not
    an alert Prometheus has seen recently, or the named instance isn't
    identifiable among the firing series), so the caller re-asks the agent.
    A None namespace matches the alert in any namespace.

    ALERTS never reflects Alertmanager silences or inhibitions, so a firing
    alert Rob already silenced came back "present" and was mailed (2026-12-17:
    a deliberately removed disk, three active silences, two triage mails).
    `live(name)`, when given, returns the label sets of that alert's instances
    Alertmanager does NOT suppress, or None when Alertmanager couldn't be
    asked. If every firing instance in scope is suppressed the verdict is
    "silenced" (not mailed). None from `live` keeps the ALERTS-only verdict:
    a broken lookup mails, it never hides."""
    ns, name, suffix = ref
    sel = 'alertname="%s"' % name   # callers limit name to [A-Za-z0-9]
    if not query("count(max_over_time(ALERTS{%s}[6h]))" % sel):
        return None
    firing = [m for m, _ in query('ALERTS{%s,alertstate="firing"}' % sel)
              if ns is None or m.get("namespace") in (None, ns)]
    if not firing:
        return "cleared"   # resolved or back to pending

    def named(rows):
        return [m for m in rows if not suffix or any(
            suffix.lower() in str(v).lower() for v in m.values())]

    if not named(firing):
        return None
    unsuppressed = live(name) if live else None
    if unsuppressed is not None and not named(
            [m for m in unsuppressed
             if ns is None or m.get("namespace") in (None, ns)]):
        return "silenced"
    return "present"


def drop_rechecked(body, items):
    """Drop PROBLEM chunks naming an alert that is also a RECHECK item, so the
    recheck alone decides whether it is mailed. Returns (body, n_dropped)."""
    refs = {(r[0], r[1]) for r in (alert_ref(i) for i in items) if r}
    if not refs or not body:
        return body, 0
    kept, dropped = [], 0
    for c in longhorn_verify._split_chunks(body):
        if any(re.search(r"(?<![\w-])%s/%s(?![A-Za-z0-9])" % (re.escape(ns), n), c)
               for ns, n in refs):
            dropped += 1
            continue
        kept.append(c)
    if not dropped:
        return body, 0
    out = "\n\n".join(kept).rstrip()
    if out and not out.lstrip().upper().startswith("PROBLEM"):
        out = "PROBLEM: " + out.lstrip()
    return out, dropped


def entity_name(agent_name):
    return ENTITY_PREFIX + re.sub(r"[^a-z0-9-]+", "-", agent_name.lower()).strip("-")


MAX_SLUG = 48
SLUG_WORDS = 6


def summary_limit(environ=None):
    """RECHECK_SUMMARY_CHARS as an int (0 = off; bad values = off)."""
    import os
    try:
        return max(0, int((environ or os.environ).get("RECHECK_SUMMARY_CHARS", "0")))
    except ValueError:
        return 0


def summarize(desc, limit):
    """First `limit` characters of the finding on one line, or None."""
    text = " ".join(_BULLET_LEAD.sub("", desc or "", count=1).split())
    text = text.replace("**", "").replace("`", "")
    return text[:limit] or None if limit > 0 else None


def slug(desc):
    """A short readable handle for a finding ("ups-1500-runtime-56-min"),
    for records whose key is an opaque auto hash. Display only, never matched."""
    words = re.findall(r"[a-z0-9]+", (desc or "").lower())[:SLUG_WORDS]
    return "-".join(words)[:MAX_SLUG].strip("-") or None


def event(key, kind, run, now=None, summary=None, slug=None):
    now = now or datetime.datetime.now(datetime.timezone.utc)
    rec = {"key": key, "event": kind, "run": run,
           "at": now.isoformat(timespec="seconds")}
    if summary:
        rec["summary"] = summary
    if slug:
        rec["slug"] = slug
    return json.dumps(rec, sort_keys=True)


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
        # Every mailed outcome resets the count: "present", plus the legacy
        # "recurring" (a pre-2026-12-13 recurring mail) and "mailed" (a PROBLEM
        # finding mailed unconfirmed, retired 2026-12-13) in old history. The
        # new "recurrence" event only records recurrence and does not reset.
        if ev.get("event") in ("present", "recurring", "mailed"):
            runs.clear()
        elif ev.get("event") == "flagged" and ev.get("run") != run:
            runs.add(ev.get("run"))
    return len(runs)


def run_id(now=None):
    """One id per scheduled run. Hour resolution, so a same-hour Job retry is
    not counted twice; the 6h/daily/weekly crons never share an hour."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    return now.strftime("%Y-%m-%dT%H")


# An alert name anywhere in the description, for items keyed by component
# rather than by alert (`[kube-system/etcd] etcdHighNumberOfLeaderChanges
# firing ...`, 2026-12-06). Any camelCase word qualifies (alert names may start
# lower-case); Prometheus decides which are alerts, so words like OOMKilled cost
# one query and are discarded.
_ALERT_WORD = re.compile(r"(?<![\w/.-])([A-Za-z][a-z0-9]*[A-Z][A-Za-z0-9]{3,})(?![\w-])")
_KEY_NS = re.compile(r"^([a-z0-9][a-z0-9-]{0,62})/")
MAX_ALERT_WORDS = 4


def item_verdict(item, query, live=None):
    """Verdict for one RECHECK item from live ALERTS, or None (ask the agent).

    An item that names `<namespace>/<AlertName>` is answered by alert_verdict.
    Otherwise every alert-like word in the description is tried, scoped to the
    key's namespace when it has one. Words Prometheus has not seen as an alert
    are ignored. If any of the remaining alerts is firing (and not suppressed
    in Alertmanager, see alert_verdict's `live`) the item is "present". If
    none is, it is "cleared" when any of them cleared, else "silenced". With
    none left it's None."""
    ref = alert_ref(item)
    if ref:
        return alert_verdict(ref, query, live)
    m = _KEY_NS.match(item.get("key", ""))
    ns = m.group(1) if m else None
    names = []
    for w in _ALERT_WORD.findall(item.get("desc", "")):
        if w not in names:
            names.append(w)
    verdicts = [v for v in (alert_verdict((ns, w, None), query, live)
                            for w in names[:MAX_ALERT_WORDS]) if v]
    if not verdicts:
        return None
    for v in ("present", "cleared"):
        if v in verdicts:
            return v
    return "silenced"
