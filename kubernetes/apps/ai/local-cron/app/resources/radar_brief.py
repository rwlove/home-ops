#!/usr/bin/env python3
"""Daily Radar morning-brief digest (local-cron, kagent tier).

Invokes the in-cluster `radar` chief-of-staff agent over A2A (via the shared,
poll-to-terminal a2a_client) and asks it for the open home-ops PRs footer.
THIS RUNNER builds the rest of the brief itself: the Vikunja Fleet Todos
lines (see `fetch_fleet_tasks` / `todo_lines` below) and today's + this
week's concierge-calendar events (see `fetch_calendar_events` below). Each
line leads with its owner persona's badge from notify-mcp's /themes registry
(see `fetch_badges` / `_mark`), and a closing key names the badges used. It
then delivers the brief to
Robert as a themed HTML email via notify-mcp (`/send`), the same private
sink the sibling local-cron digests use. notify-mcp holds the relay
recipient-lock, so this can only ever email Robert.

Why this is a digest runner, NOT triage_run.py: triage_run is a problem-only
gate (PROBLEM: -> notify, ALL CLEAR -> silent). A morning brief is a DIGEST
Robert wants every day, so it delivers the agent's reply whenever the invoke
actually COMPLETED — including a completed reply that itself reports a
source as unreachable, which is still a real, useful partial brief. It stays silent
(a2a_client never raises -> a silent skipped run, tomorrow retries, no page)
only when the agent returns no text at all. A TOTAL invoke failure that DOES
return text (task state != "completed" — e.g. the kagent runtime's "input
was not accepted; retry after the session becomes available") is an infra
failure, not a brief: emailing the raw error as a "morning brief" is inbox
junk posing as a digest, so F4 (in `main()`) suppresses that email and fails
the Job instead, surfacing through normal kagent cron-failure alerting where
infra failures belong.

The Vikunja Fleet Todos store (the laptop `whats-next` skill's Source 3) is
the brief's PRIMARY content, and the runner reads it directly with its own
read token (the same `VIKUNJA_URL`/`VIKUNJA_TOKEN` the awaiting-review count
uses). The model used to read it through vikunja-mcp, but that tool returns
one 50-task page, ordered by id. On 2026-12-02 the project held 162 tasks
over 4 pages, and page 1 (ids 2-53) held none of the 45 open tasks with a
due date, so the brief said "No tasks due today or overdue" while ~20 were
overdue. The runner pages through the whole project, keeps the open tasks,
and writes every Today / This-week todo line itself — due today, overdue,
due in the This-week window, and the top-priority fallback when nothing is
due — ranked by the rule the brief has always used (priority P5->P1, then
soonest due). If Vikunja is unreachable the brief says so in one line.
Local plan files (Source 2) remain a laptop filesystem artifact with no
in-cluster MCP tool, but that source never fed `whats-next --brief` mode
either, so there is no gap line to carry for it.

`_clean()` exists for the same reason as crusher_review.py's: the local model
can narrate its tool use inline ("Let me check the PRs... done..."). The
CONTRACT asks the agent to wrap its final answer in
<<<DIGEST>>>...<<<END>>> markers emitted once (primary path); the fallback
strips stray markers + narration lines and de-dupes repeated blocks. Markers
never reach the email. The markers are matched loosely: on 2026-12-02 the
model closed with `<<<END>>` (one `>` short), an exact match missed it, and
the stray marker was emailed as the brief's last line.

Data classification: ALL reasoning runs on the LOCAL kagent model (qwen3.6 on
the Spark via LiteLLM, modelConfig `strong`) and every calendar/PR read stays
in-cluster. The ONE thing that leaves the cluster is the short brief text in
the email notify-mcp relays to Robert (a Robert-directed private sink). Never
a public sink, never a remote model. Stdlib only (runs on the shared
local-cron python image).

Idempotency posture: matches crusher_review.py / the sibling digest runners —
`concurrencyPolicy: Forbid` + `backoffLimit: 1` (one retry in a fresh pod,
`restartPolicy: Never`) + a fresh per-run A2A session
(a2a_client appends a uuid4 per call) is the accepted at-least-once posture
for this whole digest family; a crash between a successful notify_email() and
clean exit could in principle double-send, same residual risk the siblings
carry and have not hit in production. Not re-solved here to keep this runner
consistent with its siblings rather than introducing a one-off mechanism.

Calendar lines are deterministic, not model output. The model used to pull
`calendar_list_events` itself and filter/label the result; on 2026-11-29 it
returned only one of two same-titled recurring events in the This-week window
(the Monday one vanished). Date-window filtering and day grouping are
exactly the work a weak local model drifts on, so the runner now calls
calendar-mcp's `list_events` directly (native MCP JSON-RPC, same transport
as memory_mcp_client.py), keeps the events in the window, formats each line,
and splices them into Today / the day sections. The agent is told to emit no
calendar lines, and any it emits anyway are dropped. If calendar-mcp is
unreachable the brief says so in one line instead of going silent.

Env: AGENT_URL AGENT AGENT_NAME TITLE PROMPT
     [BUDGET_SECONDS=800] [NOTIFY_URL=http://notify-mcp.mcp-system:8060/send]
     [CALENDAR_MCP_URL=http://calendar-mcp.ai.svc.cluster.local:8080/mcp]
     [VIKUNJA_URL VIKUNJA_TOKEN] (todo lines; unset -> "unreachable" note)
     [REVIEW_SINCE] (awaiting-review count; unset -> no count line)
"""
import datetime
import json
import os
import re
import sys
import urllib.request
import zoneinfo

import a2a_client
from english_gate import is_non_english

AGENT_URL = os.environ["AGENT_URL"]
# The real kagent Agent CR name (namespace `ai`) to invoke via AGENT_URL's MCP
# endpoint — distinct from AGENT_NAME (notify/title label only).
AGENT = os.environ["AGENT"]
AGENT_NAME = os.environ.get("AGENT_NAME", "radar")
TITLE = os.environ.get("TITLE", "morning brief")
BUDGET = int(os.environ.get("BUDGET_SECONDS", "800"))
NOTIFY_URL = os.environ.get("NOTIFY_URL", "http://notify-mcp.mcp-system:8060/send")
# notify-mcp's per-agent theme registry: the one persona -> badge map, so each
# brief line can lead with its owner's icon instead of a trailing name.
THEMES_URL = os.environ.get("THEMES_URL", "http://notify-mcp.mcp-system:8060/themes")
CALENDAR_MCP_URL = os.environ.get(
    "CALENDAR_MCP_URL", "http://calendar-mcp.ai.svc.cluster.local:8080/mcp")

# Output contract — owns FORMAT + one-way + never-fabricate + sourced-or-omitted.
# The model's only job now is the open-PRs footer: this runner writes every
# todo and calendar line itself (see the module docstring), and drops any
# Today / This-week section the model writes anyway (`model_footer`).
CONTRACT = (
    "\n\nOUTPUT CONTRACT — follow it exactly, it is as important as the task:\n"
    "- Reply in ENGLISH ONLY. This is a ONE-WAY notification: never ask a question "
    "or request input or confirmation — nobody can reply. If unsure, state your "
    "best assessment and proceed.\n"
    "- NEVER invent a PR or a finding; every line must come from a tool call you "
    "actually made. If the GitHub calls error or return nothing where you "
    "expected data, say so in one line — never fill the gap with a guess.\n"
    "- TODOS and CALENDAR: do NOT write any todo, task, due-date, or calendar "
    "line, and do NOT write a `### Today` or `### This week` section. This job "
    "adds all of those itself.\n"
    "- Write exactly ONE section: a `### Open PRs awaiting you` heading followed "
    "by a short, PLAIN, UNRANKED list of open home-ops PRs, one per line in the "
    "shape `PR #N (CI state) — url`, no `·` metadata, no owner. Get each PR's "
    "CI state from github_pull_request_read method get_check_runs (never "
    "get_status); write 'CI state not available' only if that call errors or "
    "returns no check runs, rather than guessing green/red. "
    "If there are no open PRs, write the heading and the single line `No open PRs.`\n"
    "- Use `- bullets` — no tables, no images; it is rendered into a themed "
    "HTML email.\n"
    "- Do NOT include any of your working in the reply: no tool-call commentary, "
    "no self-correction. Only the finished section, written once.\n"
    "- Wrap your ENTIRE final reply between a line containing exactly <<<DIGEST>>> "
    "and a line containing exactly <<<END>>>, output that block EXACTLY ONCE, and "
    "put nothing before or after the markers.\n"
    "- Do NOT call any notify/alert/email tool — THIS job delivers your reply. Just "
    "return the section as your answer."
)

# <<<DIGEST>>> / <<<END>>> markers (see CONTRACT). The model does not always
# copy them exactly (`<<<END>>` on 2026-12-02), so they are found by shape.
_START_RE = re.compile(r"<{2,}\s*DIGEST\s*>{1,}", re.IGNORECASE)
_END_RE = re.compile(r"<{2,}\s*END\s*>{1,}", re.IGNORECASE)

_NARRATION_RE = re.compile(
    r"^\s*(?:I|I'm|I've|I'll|I'd|Let me|Let's|Now|Okay|OK|Wait|Actually|First|Next|"
    r"Then|Hmm|So I|Looking|Checking|Searching|Pulling|Gathering)\b",
    re.IGNORECASE,
)

def _day_heading(d):
    """Day section heading, e.g. "Thursday, Dec 10". The date keeps a
    Sunday brief's last day (the coming Sunday) unambiguous."""
    return "%s, %s %d" % (d.strftime("%A"), d.strftime("%b"), d.day)


_SECTION_RE = re.compile(r"^\s*#{1,6}\s*(.+?)\s*$")


# --- Calendar: fetched + formatted by the runner, never by the model --------

ET = zoneinfo.ZoneInfo("America/New_York")
_PERSONA_TAG_RE = re.compile(r"^\s*\[([^\]]+)\]\s*")
_CAL_SRC_RE = re.compile(r"·\s*calendar\b", re.IGNORECASE)
_CANNED_CAL_UNREACHABLE = "_Calendar unreachable this run — calendar events not shown._"


def _mcp_post(url, payload, session):
    """POST one JSON-RPC message to a streamable-http MCP server. Returns
    (last result/error object or None, session id). The body may be plain JSON
    or an SSE stream of `data:` lines (same parsing as memory_mcp_client)."""
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    if session:
        headers["Mcp-Session-Id"] = session
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), method="POST", headers=headers)
    with urllib.request.urlopen(req, timeout=60) as r:
        body = r.read().decode("utf-8", "replace")
        session = r.headers.get("Mcp-Session-Id") or session
    out = None
    for raw in body.splitlines():
        line = raw.strip()
        if line.startswith("data:"):
            line = line[5:].strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict) and ("result" in obj or "error" in obj):
            out = obj
    return out, session


def _events_from_result(result):
    """calendar-mcp's list_events returns a list. FastMCP carries it as
    structuredContent {"result": [...]} and/or as text content holding JSON
    (one item per event, or the whole list). Accept every shape."""
    sc = result.get("structuredContent")
    if isinstance(sc, dict) and isinstance(sc.get("result"), list):
        return sc["result"]
    events = []
    for c in result.get("content") or []:
        if c.get("type") != "text":
            continue
        val = json.loads(c.get("text") or "null")
        if isinstance(val, list):
            events.extend(val)
        elif isinstance(val, dict):
            events.append(val)
    return events


def fetch_calendar_events(days, url=None):
    """Call calendar-mcp's read-only `list_events` directly. Raises on any
    failure; the caller turns that into the one-line unreachable note."""
    url = url or CALENDAR_MCP_URL
    _, session = _mcp_post(url, {
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                   "clientInfo": {"name": "radar-brief", "version": "1"}}}, None)
    _mcp_post(url, {"jsonrpc": "2.0", "method": "notifications/initialized"}, session)
    res, _ = _mcp_post(url, {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                             "params": {"name": "list_events", "arguments": {"days": days}}}, session)
    if not res:
        raise RuntimeError("no response from calendar-mcp")
    if "error" in res:
        raise RuntimeError("calendar-mcp error: %r" % res["error"])
    result = res.get("result") or {}
    if result.get("isError"):
        raise RuntimeError("calendar-mcp tool error: %r" % result.get("content"))
    return _events_from_result(result)


def _event_start(ev):
    """(ET date, "HH:MM ET" or None for an all-day event). None if unparseable."""
    raw = (ev.get("start") or "").strip()
    if not raw:
        return None
    try:
        if "T" not in raw:
            return datetime.date.fromisoformat(raw), None
        t = datetime.datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if t.tzinfo is None:
            t = t.replace(tzinfo=ET)
        t = t.astimezone(ET)
        return t.date(), t.strftime("%H:%M ET")
    except ValueError:
        return None


def fetch_badges(url=None):
    """{persona: badge emoji} from notify-mcp's /themes. Any failure returns
    {} (logged), and every line then falls back to its trailing owner name, so
    the brief never fails over icons."""
    import json
    import urllib.request
    try:
        with urllib.request.urlopen(url or THEMES_URL, timeout=10) as r:
            themes = json.load(r)
        return {k.lower(): v["badge"] for k, v in themes.items()
                if isinstance(v, dict) and v.get("badge")}
    except Exception as e:
        log("WARN: notify-mcp themes fetch failed, owners shown by name: %r" % e)
        return {}


def _mark(owner, text, badges):
    """Lead the line with the owner's badge; an owner without one keeps the
    trailing `· owner` so no line loses its owner."""
    badge = (badges or {}).get(owner)
    if badge:
        return "%s %s" % (badge, text)
    return text + (" · " + owner if owner else "")


def legend_line(text, badges):
    """The badges that actually lead a line in this brief, with their names,
    e.g. `_Key: 🩺 crusher · 🔐 cypher_`. "" when none appear."""
    used = sorted(o for o, b in (badges or {}).items() if "- %s " % b in text)
    if not used:
        return ""
    return "_Key: %s_" % " · ".join("%s %s" % (badges[o], o) for o in used)


def _event_owner(ev):
    """(owner, summary): the leading [Persona] tag, else the persona field."""
    summary = (ev.get("summary") or "").strip() or "(untitled event)"
    m = _PERSONA_TAG_RE.match(summary)
    owner = ""
    if m:
        owner = m.group(1).strip().lower()
        summary = summary[m.end():].strip()
    if not owner:
        p = (ev.get("persona") or "").strip().lower()
        owner = "" if p in ("", "-") else p
    return owner, summary


def _event_item(ev, badges=None, prefix=""):
    owner, summary = _event_owner(ev)
    return _mark(owner, "%s%s · calendar" % (prefix, summary), badges)


def calendar_lines(events, today, window_end, badges=None):
    """Split events into Today lines and This-week (date, item) pairs. Every
    event in the window is kept: same-titled events on different days are
    different sessions, so nothing is merged."""
    today_lines, week = [], []
    for ev in sorted(events, key=lambda e: e.get("start") or ""):
        st = _event_start(ev)
        if not st:
            log("WARN: calendar event with unparseable start skipped: %r" % ev.get("id"))
            continue
        d, hhmm = st
        if d == today:
            today_lines.append(_event_item(ev, badges, "%s — " % (hhmm or "all day")))
        elif today < d <= window_end:
            week.append((d, _event_item(ev, badges)))
    return today_lines, week


def _sections(text):
    """[(heading line or None, [body lines])], preamble first."""
    out = [(None, [])]
    for ln in (text or "").splitlines():
        if _SECTION_RE.match(ln):
            out.append((ln, []))
        else:
            out[-1][1].append(ln)
    return out


def _section_name(heading):
    return _SECTION_RE.match(heading).group(1).strip("*_ ").lower() if heading else ""


def build_brief(today_tasks, week_tasks, today_cal, week_cal, footer,
                fell_back=False, todos_ok=True, cal_ok=True):
    """Assemble the brief from the runner's own lines plus the model's footer.
    Today: task lines, then today's calendar events. Then one `###` day
    section (same level as Today) per date through Sunday that has anything,
    its task bullets before its calendar bullets; no day section for an
    empty date. Every item is a bullet so the email's markdown renderer never folds two
    lines into one paragraph."""
    today = []
    if not todos_ok:
        today.append(_CANNED_TODOS_UNREACHABLE)
    elif fell_back:
        today += ["_Nothing due today or overdue — top open tasks by priority:_", ""]
    today += ["- " + ln for ln in today_tasks]
    if cal_ok:
        today += ["- " + ln for ln in today_cal]
    else:
        today += ["", _CANNED_CAL_UNREACHABLE]
    if not any(ln.strip() for ln in today):
        today = ["Nothing due today."]
    parts = ["### Today\n" + "\n".join(today).strip()]

    week = sorted([(d, 0, i, ln) for i, (d, ln) in enumerate(week_tasks)]
                  + [(d, 1, i, ln) for i, (d, ln) in enumerate(week_cal)])
    if week:
        days = []
        for d, _, _, ln in week:
            if not days or days[-1][0] != d:
                days.append((d, []))
            days[-1][1].append("- " + ln)
        parts += ["### %s\n%s" % (_day_heading(d), "\n".join(items)) for d, items in days]
    if footer and footer.strip():
        parts.append(footer.strip())
    return "\n\n".join(parts)


# --- Fleet Todos: fetched + formatted by the runner, never by the model -----

_CANNED_TODOS_UNREACHABLE = (
    "_Vikunja Fleet Todos unreachable this run — todos not shown; run "
    "`whats-next --brief` in a Claude session for the backlog._"
)
# Labels that carry no ownership. Every other label on a task is its persona.
_NON_OWNER_LABELS = {"robert-action", "followup-reviewed"}
# vikunja.py's claim lock (claimed-by:<persona>@<host>/<session>) is not an
# owner either; it sorts ahead of most persona names, so it would win.
_CLAIM_PREFIX = "claimed-by:"
# Today's fallback list (only when nothing is due today or overdue).
FALLBACK_CAP = 5


def _vikunja_get(path):
    url = os.environ.get("VIKUNJA_URL", "").rstrip("/")
    token = os.environ.get("VIKUNJA_TOKEN", "")
    if not (url and token):
        raise RuntimeError("VIKUNJA_URL / VIKUNJA_TOKEN not set")
    req = urllib.request.Request(url + path, headers={"Authorization": "Bearer " + token})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode() or "null")


def fetch_fleet_tasks():
    """Every task in the Fleet Todos project, done or not, all pages. The
    tasks endpoint serves 50 per page in id order, so the first page alone
    misses most of the backlog. Raises on any failure."""
    pid = next(p["id"] for p in _vikunja_get("/projects?per_page=50") if p.get("title") == "Fleet Todos")
    tasks, page = [], 1
    while True:
        chunk = _vikunja_get("/projects/%d/tasks?page=%d&per_page=50" % (pid, page)) or []
        tasks.extend(chunk)
        if len(chunk) < 50:
            return tasks
        page += 1


def _task_due(task):
    """ET calendar date of the task's due date, or None when it has none
    (Vikunja reports "no due date" as year 1)."""
    raw = (task.get("due_date") or "").strip()
    if not raw or raw.startswith("0001"):
        return None
    try:
        t = datetime.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=ET)
    return t.astimezone(ET).date()


def _task_labels(task):
    return {(lb.get("title") or "").strip().lower() for lb in (task.get("labels") or [])} - {""}


# The todo's Obsidian overview note, as written into the Vikunja description by
# the laptop `_shared/vikunja.py note` helper. It is an https link to the
# obsidian-link redirect page (collab/obsidian-link), because mail clients drop
# obsidian:// hrefs and notify-mcp only renders http(s) links.
_OVERVIEW_RE = re.compile(r"https://obsidian-link\.[A-Za-z0-9.-]+/todos/[A-Za-z0-9._-]+")


def _overview_url(task):
    m = _OVERVIEW_RE.search(task.get("description") or "")
    return m.group(0) if m else ""


def _task_item(task, badges=None, prefix=""):
    """`<badge> <prefix><title> (P3, robert-action)`: the owner is the leading
    [Persona] tag, falling back to the task's persona label; see _mark. The
    title links to the todo's overview note when it has one."""
    title = (task.get("title") or "").strip() or "(untitled task)"
    m = _PERSONA_TAG_RE.match(title)
    owner = ""
    if m:
        owner = m.group(1).strip().lower()
        title = title[m.end():].strip()
    url = _overview_url(task)
    if url:
        # Brackets in the title would end notify-mcp's [text](url) match early.
        title = "[%s](%s)" % (title.replace("[", "(").replace("]", ")"), url)
    labels = _task_labels(task)
    if not owner:
        owner = next(iter(sorted(lb for lb in labels - _NON_OWNER_LABELS
                                 if not lb.startswith(_CLAIM_PREFIX))), "")
    meta = []
    if task.get("priority"):
        meta.append("P%d" % task["priority"])
    if "robert-action" in labels:
        meta.append("robert-action")
    if meta:
        title += " (%s)" % ", ".join(meta)
    return _mark(owner, prefix + title, badges)


def _rank(task):
    """The brief's ranking rule: priority P5->P1, then soonest due (undated
    last), then robert-action first, then oldest task."""
    due = _task_due(task)
    return (-(task.get("priority") or 0), due or datetime.date.max,
            "robert-action" not in _task_labels(task), task.get("id") or 0)


def todo_lines(tasks, today, window_end, cap=FALLBACK_CAP, badges=None):
    """Split the open tasks into Today lines and This-week (date, item)
    pairs. Today holds every task due today or overdue (never cut). Only when
    there are none does it fall back to the top `cap` open tasks not already
    in a day section. Returns (today_lines, week_pairs, fell_back)."""
    open_tasks = [t for t in tasks if not t.get("done")]
    due_now, week, rest = [], [], []
    for t in open_tasks:
        d = _task_due(t)
        if d is not None and d <= today:
            due_now.append(t)
        elif d is not None and d <= window_end:
            week.append(t)
        else:
            rest.append(t)
    week_pairs = [(_task_due(t), _task_item(t, badges))
                  for t in sorted(week, key=lambda t: (_task_due(t), _rank(t)))]
    if due_now:
        lines = [_task_item(t, badges, "%s — " % ("today" if _task_due(t) == today else "overdue"))
                 for t in sorted(due_now, key=_rank)]
        return lines, week_pairs, False
    return [_task_item(t, badges) for t in sorted(rest, key=_rank)[:cap]], week_pairs, True


def model_footer(text):
    """Keep only the sections the model still owns (the open-PRs footer).
    Any Today / This-week section or loose preamble it writes is dropped:
    those lines are the runner's now."""
    keep = []
    for h, body in _sections(text):
        if h is None or _section_name(h) in ("today", "this week"):
            if any(ln.strip() for ln in body):
                log("dropped model-written %s block" % (_section_name(h) or "preamble"))
            continue
        body = [ln for ln in body if not _CAL_SRC_RE.search(ln)]
        keep.append("\n".join([h] + body).strip())
    return "\n\n".join(keep)


def awaiting_review_line(tasks):
    """One deterministic line: how many Fleet Todos were completed since
    REVIEW_SINCE without the `followup-reviewed` label, i.e. still owed the
    Claude-persona follow-up review that runs in a laptop session (whats-next).
    The RUNNER computes this from the tasks it fetched; the model never counts
    it. Returns "" when nothing is waiting, when REVIEW_SINCE isn't set, when
    the fetch failed (tasks is None), or on any error (logged), so the brief
    never fails over this line."""
    since = os.environ.get("REVIEW_SINCE", "")
    if not since or tasks is None:
        return ""
    try:
        cutoff = datetime.datetime.fromisoformat(since.replace("Z", "+00:00"))
        count = 0
        for t in tasks:
            done_at = t.get("done_at") or ""
            if not t.get("done") or not done_at or done_at.startswith("0001"):
                continue
            if datetime.datetime.fromisoformat(done_at.replace("Z", "+00:00")) < cutoff:
                continue
            if "followup-reviewed" in {lb.get("title") for lb in (t.get("labels") or [])}:
                continue
            count += 1
    except Exception as e:
        log("WARN: awaiting-review count failed: %r" % e)
        return ""
    log("RADAR_BRIEF_AWAITING_REVIEW=%d" % count)
    if not count:
        return ""
    return ("**Completed todos awaiting follow-up review:** %d (run `whats-next` "
            "in a Claude session)" % count)


def log(m):
    print(m, flush=True)


def _dedupe_blocks(text):
    seen = set()
    out = []
    for para in re.split(r"\n\s*\n", text):
        norm = re.sub(r"\s+", " ", para).strip().lower()
        if not norm or norm in seen:
            continue
        seen.add(norm)
        out.append(para.strip())
    return "\n\n".join(out)


def _clean(text):
    """Reduce the agent's raw reply to the single digest block we email. See
    crusher_review.py's `_clean()` for the full rationale — same contract."""
    if not text or not text.strip():
        return text
    s = text.strip()

    starts = list(_START_RE.finditer(s))
    if starts:
        start = starts[-1].end()
        end = _END_RE.search(s, start)
        inner = (s[start:end.start()] if end else s[start:]).strip()
        inner = "\n".join(ln for ln in inner.splitlines() if not _END_RE.search(ln)).strip()
        if inner:
            return inner

    lines = [
        ln for ln in s.splitlines()
        if not _START_RE.search(ln) and not _END_RE.search(ln)
        and not _NARRATION_RE.match(ln)
    ]
    cleaned = _dedupe_blocks("\n".join(lines).strip())
    return cleaned or s


def notify_email(subject, body):
    """POST a themed HTML email through notify-mcp's /send route. No auth: notify-mcp
    holds the recipient-lock, so it can still only ever email Robert."""
    import json
    import urllib.request
    data = json.dumps({"subject": subject, "body": body, "agent": AGENT_NAME}).encode()
    req = urllib.request.Request(NOTIFY_URL, data=data, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.getcode()


def main():
    # The container's TZ=America/New_York env makes date.today() the correct
    # ET calendar date (same tz handling the email-subject `day` below already
    # relies on). The runner owns every dated line, so the model only needs
    # the date as an anchor (F3: never let it guess "today").
    today = datetime.date.today()
    # "This week" runs TOMORROW through Sunday: anything dated today is
    # Today-only, and the week ends where the calendar week does (a Monday
    # brief covers Tue-Sun). A Sunday brief would otherwise have an empty
    # week, so it covers the coming Mon-Sun instead; each day heading carries
    # its date, so that window's last day reads as the coming Sunday.
    window_end = today + datetime.timedelta(days=(6 - today.weekday()) or 7)
    date_context = (
        "Today's actual date is %s (America/New_York). Do NOT assume, guess, "
        "or carry over any other date.\n\n" % today.isoformat()
    )
    prompt = date_context + os.environ["PROMPT"].strip() + CONTRACT
    day = today.isoformat()

    # Log BEFORE the long blocking agent call so Vector has a non-empty file
    # to ship even if the pod is killed mid-call (same fix as
    # warren_plan_refresh.py). Fixed vocabulary, no figures.
    log("radar-brief: invoking agent=%s budget=%ds" % (AGENT, BUDGET))
    text, state = a2a_client.call_agent(AGENT_URL, AGENT, prompt, budget=BUDGET, message_id="radar-brief")
    text = _clean(text)

    if not text:
        log("no agent text (state=%s) — silent skipped run; tomorrow retries" % state)
        log("RADAR_BRIEF_RESULT=skipped agent=%s state=%s" % (AGENT_NAME, state))
        return 0

    # F4 — a TOTAL invoke failure (the task never reached a completed state)
    # is an infra failure, not a brief: emailing the raw error text as a
    # "morning brief" is inbox junk posing as a digest. Gate strictly on the
    # task STATE, never on string-matching the text — a `state=completed`
    # reply that itself reports a source as unreachable is still a real,
    # useful partial brief and MUST still email.
    # Only a non-"completed" state (failed/transport-error/canceled/...)
    # means the invoke itself never finished; suppress the email and fail
    # the Job so it surfaces through normal kagent cron-failure alerting
    # instead of a silent skip (the `not text` branch above) OR a bogus
    # "brief".
    if state != "completed":
        log("invoke did not complete (state=%s) — suppressing email, failing the Job" % state)
        log("reply text (NOT emailed, withheld from log): %s" % a2a_client.fingerprint(text))
        log("RADAR_BRIEF_RESULT=invoke-failed agent=%s state=%s" % (AGENT_NAME, state))
        return 1

    footer = model_footer(text)

    badges = fetch_badges()

    # Todo lines come from the runner, never the model (see module doc).
    tasks, todos_ok = None, True
    today_tasks, week_tasks, fell_back = [], [], False
    try:
        tasks = fetch_fleet_tasks()
        today_tasks, week_tasks, fell_back = todo_lines(tasks, today, window_end, badges=badges)
        log("RADAR_BRIEF_TODOS=%d open=%d today=%d week=%d fallback=%s" % (
            len(tasks), sum(1 for t in tasks if not t.get("done")),
            len(today_tasks), len(week_tasks), fell_back))
    except Exception as e:
        todos_ok = False
        log("WARN: Vikunja fetch failed: %r" % e)

    # Calendar lines come from the runner, never the model (see module doc).
    # +1 day of slack so an event late on window_end survives the UTC-based
    # look-ahead in calendar-mcp; calendar_lines() trims to the exact window.
    cal_ok, today_cal, week_cal = True, [], []
    try:
        events = fetch_calendar_events((window_end - today).days + 2)
        today_cal, week_cal = calendar_lines(events, today, window_end, badges)
        log("RADAR_BRIEF_CALENDAR=%d today=%d week=%d" % (len(events), len(today_cal), len(week_cal)))
    except Exception as e:
        cal_ok = False
        log("WARN: calendar fetch failed: %r" % e)
    text = build_brief(today_tasks, week_tasks, today_cal, week_cal, footer,
                       fell_back=fell_back, todos_ok=todos_ok, cal_ok=cal_ok)

    # English-only send-gate (shared english_gate; home-ops#15899). A CJK-drifted brief
    # is unreadable to Rob; suppress it as a silent skipped run (the daily cadence
    # retries). An adherence miss, not an infra failure — return 0, never page.
    if is_non_english(text):
        log("non-English reply (CJK detected) — English-only contract violated; "
            "suppressing brief (silent skipped run)")
        log("RADAR_BRIEF_RESULT=skipped-non-english agent=%s state=%s" % (AGENT_NAME, state))
        return 0

    review = awaiting_review_line(tasks)
    if review:
        text = text.rstrip() + "\n\n" + review
    legend = legend_line(text, badges)
    if legend:
        text = text.rstrip() + "\n\n" + legend

    log("----- %s (state=%s) -----" % (TITLE, state))
    log("brief %s" % a2a_client.fingerprint(text))
    try:
        code = notify_email("%s — %s" % (TITLE, day), text)
        log("brief emailed via notify-mcp (HTTP %s)" % code)
        log("RADAR_BRIEF_RESULT=sent agent=%s" % AGENT_NAME)
    except Exception as e:
        log("WARN: notify-mcp delivery failed: %r" % e)
        log("RADAR_BRIEF_RESULT=delivery-failed agent=%s" % AGENT_NAME)
    return 0


if __name__ == "__main__":
    sys.exit(main())
