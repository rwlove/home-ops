#!/usr/bin/env python3
"""Deterministic output gate for the ledger Paperless inbox-triage cron.

Why this is its own runner, not triage_run.py: the first manual run of the
shared runner emailed document titles (including a medical provider name, a
property document and a vendor) even though the agent's prompt forbade titles.
A prompt is not a control. triage_run.py passes the agent's prose through (strip
heuristics + a PROBLEM:/ALL CLEAR tag gate), which cannot enforce "no titles"
because a title is just text. This runner inverts that: the agent must answer in
a rigid one-line-per-document grammar, every line is parsed with a strict
regex, anything that does not match ENTIRELY is dropped, and the email body is
rendered from the parsed fields only. The raw agent text is never emailed and
never logged (only counts), so a title or a sentence the model improvises cannot
reach the sink or the log pipeline.

Line grammar (the only thing that can reach the email):

  <doc_id> | correspondent: <v> | type: <v> | tags: <v[, v...]> | duplicate-of: <doc_id|none>

  doc_id / duplicate-of   integers
  correspondent / type    NEW | ok | a short name
  tags                    NEW | ok | up to 6 short names
  short name              [A-Za-z0-9][A-Za-z0-9 &'./-]{0,39}   (no parentheses,
                          quotes, colons, brackets, asterisks or underscores, so
                          nothing can open markdown/HTML in the rendered email)
  or the single line      ALL CLEAR

Further deterministic controls:
  * grounding: a reply from a turn with zero tool calls read nothing this run, so
    it is not sent (same fail-open rule as triage_run.is_ungrounded).
  * scrub: every name field is checked with scrub.scrub; a line whose fields
    contain an internal IP / hostname is DROPPED (not mangled). The final body is
    NOT passed through scrub, because it carries the Paperless link host, which
    is under the scrubbed cluster domain. The links are built here from the
    integer ids and PAPERLESS_URL, after the fields have been vetted, so the only
    non-scrubbed host in the body is the one this runner wrote.
  * the charset is ASCII-only, so it also subsumes the english_gate CJK check.

Rendering: each document id and each duplicate-of id is a markdown link to
<PAPERLESS_URL>/documents/<id>/details. notify-mcp's /send renders
`[text](https://...)` as an <a href> (containers/notify-mcp server.py `_inline`).

Result vocabulary (logged as TRIAGE_RESULT=, same as triage_run so the existing
kagent-triage Loki rules apply): sent, allclear, empty, malformed, ungrounded,
overflow, error. Only `error` exits non-zero.

Env: AGENT_URL AGENT PROMPT PAPERLESS_URL
     [AGENT_NAME=ledger] [TITLE] [BUDGET_SECONDS=800] [BACKEND_RETRY_SECONDS=900]
     [NOTIFY_URL=http://notify-mcp.mcp-system:8060/send] [SCRUB_DOMAINS]
"""
import datetime
import json
import os
import re
import sys
import time
import urllib.request

import a2a_client
import scrub

MAX_LINES = 25
MAX_TAGS = 6
FOOTER = "Proposals only. Ledger applied nothing."

_KEYWORDS = {"new", "ok", "none"}
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9 &'./-]{0,39}", re.ASCII)
_LINE = re.compile(
    r"(?:[-*]\s+)?"
    r"(?P<doc>\d{1,9})\s*\|\s*"
    r"correspondent:\s*(?P<corr>[^|]+?)\s*\|\s*"
    r"type:\s*(?P<type>[^|]+?)\s*\|\s*"
    r"tags:\s*(?P<tags>[^|]+?)\s*\|\s*"
    r"duplicate-of:\s*(?P<dup>\d{1,9}|none)",
    re.ASCII,
)
_ALL_CLEAR = re.compile(r"ALL CLEAR\.?", re.IGNORECASE)

# Output contract appended to the per-cron PROMPT. It states the grammar; the
# parser below is what actually enforces it.
CONTRACT = (
    "\n\nOUTPUT CONTRACT - follow it exactly; the reply is machine-parsed and any "
    "line that does not match is discarded:\n"
    "- Reply in ENGLISH ONLY. This is a ONE-WAY notification: never ask a question.\n"
    "- Output exactly ONE line per document, in exactly this form and nothing else:\n"
    "  <doc_id> | correspondent: <value> | type: <value> | tags: <value> | "
    "duplicate-of: <doc_id or none>\n"
    "- <doc_id> and duplicate-of are plain integers.\n"
    "- correspondent and type: the word ok if the document already has an "
    "acceptable one, the word NEW if no existing one fits, otherwise the exact "
    "name of an EXISTING correspondent / document type you read this run.\n"
    "- tags: the word ok if its tags are fine, NEW if none fits, otherwise a "
    "comma-separated list of up to 6 EXISTING tag names.\n"
    "- Names use only letters, digits, spaces and & ' - . / and are at most 40 "
    "characters. No parentheses, quotes, colons, asterisks or brackets anywhere.\n"
    "- NEVER write a document title, filename, a name taken from a document's "
    "content, a date, an amount, or any account / policy / claim / member number.\n"
    "- No bullets, headings, bold, preamble, explanation or closing text. At most "
    "%d lines.\n"
    "- If no document needs triage, reply with exactly: ALL CLEAR\n"
    "GROUNDING: every proposal must rest on tool results you read THIS run; if a "
    "tool fails, skip that document rather than guess." % MAX_LINES
)

RETRY_PREFACE = (
    "NOTE: an earlier attempt this run returned no usable reply. Do NOT ask any "
    "question. Run your read-only tool checks again first - a reply not based on "
    "tool results read in THIS conversation is discarded - then answer ONLY in the "
    "required one-line-per-document format, or exactly ALL CLEAR.\n\n"
)


def log(m):
    print(m, flush=True)


def _field_ok(v):
    """A correspondent/type value: keyword or conservative short name."""
    return v.lower() in ("new", "ok") or bool(_NAME.fullmatch(v))


def _parse_tags(v):
    """Return the normalised tags value, or None if invalid."""
    if v.lower() in ("new", "ok"):
        return "NEW" if v.lower() == "new" else "ok"
    parts = [p.strip() for p in v.split(",")]
    if not parts or len(parts) > MAX_TAGS:
        return None
    for p in parts:
        if not _NAME.fullmatch(p) or p.lower() in _KEYWORDS:
            return None
    return parts


def _norm(v):
    return {"new": "NEW", "ok": "ok"}.get(v.lower(), v)


def parse(text):
    """Parse the agent reply.

    Returns (rows, dropped, all_clear). `rows` are dicts of vetted fields;
    `dropped` counts non-empty lines that were rejected (never their content);
    `all_clear` is True when a bare ALL CLEAR line was seen.
    """
    rows, dropped, all_clear, seen = [], 0, False, set()
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        if _ALL_CLEAR.fullmatch(line):
            all_clear = True
            continue
        m = _LINE.fullmatch(line)
        if not m:
            dropped += 1
            continue
        corr, typ, tags = m["corr"].strip(), m["type"].strip(), _parse_tags(m["tags"].strip())
        if not _field_ok(corr) or not _field_ok(typ) or tags is None:
            dropped += 1
            continue
        # Scrub gate: an internal IP/hostname in any name field drops the line.
        probe = " | ".join([corr, typ] + (tags if isinstance(tags, list) else [tags]))
        if scrub.scrub(probe)[1]:
            dropped += 1
            continue
        doc = int(m["doc"])
        if doc in seen:
            dropped += 1
            continue
        seen.add(doc)
        rows.append({
            "doc": doc,
            "corr": _norm(corr),
            "type": _norm(typ),
            "tags": tags,
            "dup": None if m["dup"] == "none" else int(m["dup"]),
        })
    return rows, dropped, all_clear


def _actionable(r):
    return not (r["corr"] == "ok" and r["type"] == "ok" and r["tags"] == "ok"
                and r["dup"] is None)


def doc_link(base, doc_id):
    return "[%d](%s/documents/%d/details)" % (doc_id, base, doc_id)


def _show(v):
    return "new needed" if v == "NEW" else v


def render(rows, base):
    """Markdown body built only from vetted fields + the runner's own link base."""
    out = ["Proposed Paperless inbox triage, one line per document:", ""]
    for r in rows:
        bits = []
        for label, v in (("correspondent", r["corr"]), ("type", r["type"])):
            if v != "ok":
                bits.append("%s: %s" % (label, _show(v)))
        t = r["tags"]
        if t != "ok":
            bits.append("tags: %s" % ("new needed" if t == "NEW" else ", ".join(t)))
        if r["dup"] is not None:
            bits.append("duplicate of %s" % doc_link(base, r["dup"]))
        out.append("- Document %s - %s" % (doc_link(base, r["doc"]), "; ".join(bits)))
    out += ["", FOOTER]
    return "\n".join(out)


def is_ungrounded(agent_url, turn, tool_calls=None):
    n = (tool_calls or a2a_client.turn_tool_calls)(
        agent_url, (turn or {}).get("session_id"), (turn or {}).get("task_id"))
    if n is None:
        log("grounding: tool-call count unavailable - not gating (fail-open)")
        return False
    log("grounding: replying turn made %d tool call(s)" % n)
    return n == 0


def notify_email(url, agent_name, subject, body):
    # Deliberately NO scrub.scrub(body): the body carries the Paperless link host
    # (under the scrubbed cluster domain). Name fields were vetted in parse().
    data = json.dumps({"subject": subject, "body": body, "agent": agent_name}).encode()
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.getcode()


def _base_url():
    base = os.environ["PAPERLESS_URL"].strip().rstrip("/")
    if not re.fullmatch(r"https://[A-Za-z0-9.-]+(?::\d+)?", base):
        raise ValueError("PAPERLESS_URL must be a bare https origin")
    return base


def main():
    agent_url = os.environ["AGENT_URL"]
    agent = os.environ["AGENT"]
    agent_name = os.environ.get("AGENT_NAME", "ledger")
    title = os.environ.get("TITLE", "ledger inbox triage")
    budget = int(os.environ.get("BUDGET_SECONDS", "800"))
    notify_url = os.environ.get("NOTIFY_URL", "http://notify-mcp.mcp-system:8060/send")
    base = _base_url()
    day = datetime.date.today().isoformat()

    prompt_first = os.environ["PROMPT"].strip() + CONTRACT
    prompt_retry = RETRY_PREFACE + prompt_first
    per_call = max(60, int(budget * 0.5))
    backend_window = int(os.environ.get("BACKEND_RETRY_SECONDS", "900"))
    deadline = time.monotonic() + backend_window
    backoff = 20
    result, retried = None, False

    log("ledger-triage: invoking agent=%s budget=%ds per call, backend window=%ds"
        % (agent, per_call, backend_window))
    while True:
        text, state, turn = a2a_client.call_agent_detail(
            agent_url, agent, prompt_retry if retried else prompt_first,
            budget=per_call, message_id="ledger-triage-retry" if retried else "ledger-triage")

        if a2a_client.is_context_overflow(text, state):
            result = "overflow"
            log("context window exceeded (state=%s); not re-asking" % state)
            break

        if a2a_client.is_backend_unavailable(text, state):
            remaining = int(deadline - time.monotonic())
            if remaining <= 0:
                result = "error"
                log("backend/model unavailable (state=%s) and the %ds requeue window "
                    "is spent - giving up this cycle" % (state, backend_window))
                break
            wait = min(backoff, max(1, remaining))
            log("backend/model unavailable (state=%s) - retry in %ds" % (state, wait))
            time.sleep(wait)
            backoff = min(backoff * 2, 120)
            continue

        if not text:
            result = "empty"
            log("no agent text (state=%s)" % state)
        else:
            # The raw reply is never logged or emailed: only parsed fields are.
            rows, dropped, all_clear = parse(text)
            if dropped:
                log("dropped %d non-conforming line(s)" % dropped)
            if len(rows) > MAX_LINES:
                log("capped %d valid line(s) to %d" % (len(rows), MAX_LINES))
                rows = rows[:MAX_LINES]
            todo = [r for r in rows if _actionable(r)]
            if not rows and dropped:
                result = "malformed"
                log("all %d lines malformed - nothing sent" % dropped)
            elif not rows and all_clear:
                result = "allclear"
                log("ALL CLEAR - nothing sent")
            elif not rows:
                result = "empty"
                log("no parsable lines - nothing sent")
            elif not todo:
                result = "allclear"
                log("every parsed line was a no-op - nothing sent")
            elif is_ungrounded(agent_url, turn):
                result = "ungrounded"
                log("reply made zero tool calls (session %s task %s) - not notifying"
                    % (turn.get("session_id"), turn.get("task_id")))
            else:
                result = "sent"
                try:
                    code = notify_email(notify_url, agent_name,
                                        "%s - %s" % (title, day), render(todo, base))
                    log("triage emailed (HTTP %s, %d document(s))" % (code, len(todo)))
                except Exception as e:
                    log("WARN: notify-mcp delivery failed: %r" % e)
                    result = "delivery-failed"

        if result in ("allclear", "sent", "delivery-failed"):
            break
        if not retried:
            retried = True
            log("unproductive (%s), backend reachable - re-asking once" % result)
            continue
        break

    log("TRIAGE_RESULT=%s agent=%s" % (result, agent_name))
    return 1 if result == "error" else 0


if __name__ == "__main__":
    sys.exit(main())
