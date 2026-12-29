#!/usr/bin/env python3
"""Shared triage runner for the kagent watcher fleet (local-cron).

Each triage cron sets a few env vars and execs this. It asks the named read-only
kagent operator (over the shared, poll-to-terminal a2a_client) to sweep its
domain for ACTIONABLE PROBLEMS ONLY, then applies the fleet's positive send-gate:

  PROBLEM: (actionable problem + proposed fix)   -> themed HTML email (notify-mcp)
  ALL CLEAR / empty / non-terminal / malformed   -> silent (exit 0, NEVER notifies)
  PROBLEM: from a turn with ZERO tool calls      -> silent (`ungrounded`)

Watchers report problems-with-fixes, never healthy status or benign artifacts —
"all green" is simply silence. There is intentionally ONE sink (email): a problem
mail, nothing else. (The old URGENT→pager tier was dropped 2026-10-02 per Rob —
email-only; restore a pager branch here if same-day paging is wanted again.)

Two failure modes get two different retries:

  * MODEL BACKEND UNAVAILABLE — the agent can't reach its model (GPU busy/down on
    the P40 / Spark, or LiteLLM rolling): a transport error to the agent, or a
    `failed` task whose text names an upstream model/transport error. This is
    RETRYABLE. The run is NOT dropped — we back off and re-ask the SAME agent, in a
    loop, until the GPU model is serving again or the BACKEND_RETRY_SECONDS window
    is spent. "Missing GPU → go back in the queue, retry when available." The
    agent's own model call is the GPU gate: once the backend serves, the call
    succeeds. Only if the window is exhausted does the run terminate as `error`
    (so a terminal `error` means "GPU unavailable AND the job already failed
    repeatedly") — that, recurring, is the one thing worth paging on.

  * ADHERENCE MISS — the backend WAS reachable but the reply is empty / malformed
    (a clarifying question, a near-miss tag, a dropped reply, a wrong-language
    ramble): the flaky local-model "adherence wall." The agent is re-asked ONCE
    with a firm corrective preface, then the run gives up SILENTLY (the next
    scheduled sweep covers it). The two adherence attempts SPLIT the budget.

Backend-unavailability classifies as `error` (transport), never `malformed` —
`malformed` is reserved for a reachable model that broke the tag contract. This
keeps the kagent-triage alert naming the real cause (GPU vs model drift).

Why this replaces the old inline `curl … | jq` shell block: that one-shot died
(`exit 1` → KubeJobFailed page) whenever the agent took longer than the curl
timeout or returned an async/empty task. Here a slow or empty agent degrades to a
SILENT skipped run — the next scheduled sweep covers it — and only genuine,
tagged findings ever reach a sink. Root-cause note: F1 in
plans/wise-tinkering-fern.md. Stdlib only.

Recheck (opt-in, resources/recheck.py): with RECHECK_DELAY_SECONDS set, the
agent may put a possibly-transient item under RECHECK: instead of PROBLEM:.
The runner records every item, PROBLEM findings included, in memory-mcp,
waits, re-checks them (live HA state, live ALERTS, then the agent), and mails
only the ones still present as one flat list. Fail closed: an item nothing could
re-check (inconclusive), PROBLEM-origin or not, is never mailed; the next sweep
covers a real problem. Recurrence is marked on a mailed line, never a trigger.
The leading protocol tag never reaches the mail. RECHECK items the cilium
verifiers already disprove are dropped before the wait (gate_recheck_items),
neither re-asked nor mailed.

Env: AGENT_URL AGENT AGENT_NAME TITLE PROMPT
     [BUDGET_SECONDS=800] [NOTIFY_URL=http://notify-mcp.mcp-system:8060/send]
     [PROMPT_OVERRIDE]  (test hook — replaces PROMPT only, gate is unchanged)
     [RECHECK_DELAY_SECONDS=0 (off)] [RECHECK_RECUR_THRESHOLD=3]
     [RECHECK_RECUR_DAYS=7] [MEMORY_MCP_URL]
"""
import datetime
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request

import a2a_client
import cilium_verify
import ha_verify
import infra_verify
import longhorn_digest
import longhorn_verify
import memory_mcp_client
import observability_verify
import recheck
import scrub
from english_gate import is_non_english

# The tag must LEAD a line, but tolerate the light markdown the CONTRACT permits
# (**bold**, ## heading, > quote, list dash) — a `**PROBLEM**` finding must NOT be
# dropped for not being the bare literal `PROBLEM:` (we once lost a real page to a
# `FY:`/`FYI:` near-miss, 2026-09-30). Line-anchored + word boundary so mid-prose
# "...is a problem" never matches. First leading tag wins. PROBLEM is the canonical
# problem tag the CONTRACT asks for; URGENT/FYI/ISSUE are accepted as aliases so a
# habit-driven reply still routes to the (single) email sink rather than being
# silently dropped as malformed — under email-only they all mean "actionable".
# The trailing capture holds the rest of the tag's line so a "PROBLEM: None
# detected … ALL CLEAR" near-miss (a healthy narrative mislabelled PROBLEM, seen
# 2026-10-04 from the strong-tier network-operator) can be demoted to allclear
# instead of paging. `.search()` still takes the FIRST leading tag.
_TAG_RE = re.compile(
    r"(?im)^[ \t>*_#`.\-]*(ALL[ \t]+CLEAR|PROBLEM|URGENT|FYI|ISSUE)\b(.*)$"
)
# A problem tag whose line immediately continues with a no-op negation is not a
# real finding — treat it as allclear (silent) rather than emailing.
_NEGATION = re.compile(
    r"(?i)^[ \t:*_`.–—-]*(none|no\b|nothing|n/?a|all[ \t]*clear|no problem|no issue)"
)

# English-only send-gate. The local qwen model intermittently drifts into a non-English
# language mid-reply despite the English-only contract (seen live 2026-11-13: a full-Chinese
# storage sweep). Such a reply is useless to the reader (English only) AND defeats the
# English-anchored tag heuristics above, so a CJK-bearing body must NEVER reach the email
# sink — even when it leads with a correct English `PROBLEM:` tag. The gate itself now lives
# in the shared english_gate module (is_non_english, imported at top; home-ops#15899,
# centralized 2026-11-16) so the sibling senders enforce the identical rule.


def classify_tag(text):
    m = _TAG_RE.search(text)
    if not m:
        return None
    tag = re.sub(r"\s+", " ", m.group(1).upper())
    if tag == "ALL CLEAR" or _NEGATION.match(m.group(2)):
        return "allclear"
    return "problem"  # PROBLEM / URGENT / FYI / ISSUE → actionable → email


# DETERMINISTIC ROSTER BACKSTOP. A reachable local model routinely leads with a
# real PROBLEM: finding (correctly tripping the gate) then tacks on a healthy /
# "Not actionable" roster the CONTRACT forbids — the adherence wall. The gate ships
# the whole blob, so Rob gets the one real item buried under reassurance he has
# repeatedly, emphatically rejected (4 correction emails 2026-10-17; see
# feedback_digests_problems_only_no_allclear_roster). A 7B model won't reliably
# obey the negative instruction, so we cut the body at the first line that INTRODUCES
# such a section. Anchored to a line start that allows only whitespace / bold /
# heading / quote markdown — NOT a list dash — so a bulleted *problem* line ("- ...")
# is never a cut point; roster SECTION HEADERS in every observed case are standalone
# lines ("Not actionable:", "ALL CLEAR:", "All other firing alerts are
# non-actionable:"). Markers kept tight + logged on every cut so false cuts surface.
_ROSTER_CUT = re.compile(
    r"(?im)^[ \t>*_#`]*(?:"
    r"not[ \t]+actionable"
    r"|all[ \t]+clear"
    r"|all[ \t]+other\b"
    r"|all[ \t]+(?:bridge|pod|integration|hub)s?\b"
    r"|pending[ \t]+alerts?\b"
    r"|for[ \t]+reference\b"
    r"|no[ \t]+(?:other[ \t]+)?action[ \t]+(?:needed|required)"
    r"|not[ \t]+load[- \t]*bearing"
    r"|worth[ \t]+monitoring"
    r")"
)


def strip_roster(text):
    """Cut a trailing benign/all-clear roster off an otherwise-actionable reply.
    Returns the body up to (not including) the first roster-marker line, rstripped.
    No marker → text unchanged."""
    m = _ROSTER_CUT.search(text)
    return text[:m.start()].rstrip() if m else text


# PER-ITEM ROSTER BACKSTOP. `_ROSTER_CUT` only fires on a standalone section
# header, so a model that writes its healthy roster as ordinary list items —
# "- cert-manager: … All clear." / "- CNP drops: … No action needed." — ships
# every one of them (network-triage, 2026-11-30: 4 of 7 bullets). An item is
# dropped only when its LAST sentence is a bare benign verdict AND it proposes
# nothing; an item that also carries "Propose"/"next step"/URGENT stays, so a
# real finding that merely mentions a healthy neighbour is never cut.
_ITEM_START = re.compile(r"^[ \t]*(?:[-*]\s|\d+[.)]\s|\*\*\S)")
_BENIGN_VERDICT = re.compile(
    r"(?i)(?:^|[.;:!)\u2014\u2013-]\s*)[*_`]*(?:all[ \t]+clear|no[ \t]+action[ \t]+"
    r"(?:is[ \t]+)?(?:needed|required)|not[ \t]+actionable|nothing[ \t]+to[ \t]+do|"
    r"no[ \t]+issues?(?:[ \t]+(?:found|detected))?)[ \t*_`]*[.!]?[ \t*_`]*$"
)
_ITEM_KEEP = re.compile(r"(?i)propos|next[ \t]+step|\burgent\b|\bfix\b")


def _is_item(line):
    """A list item, but never the tag line: "**PROBLEM:** ... All clear." leads
    with bold like an item, and dropping it drops the whole email."""
    return bool(_ITEM_START.match(line)) and not _TAG_RE.match(line)


def strip_benign_items(text, log=None):
    """Drop list items whose closing verdict is benign ("All clear.", "No action
    needed.") and that propose nothing. Line-preserving; non-item lines (the
    tag line, prose) are never touched. No benign item -> text unchanged."""
    items, cur = [], []
    for line in text.split("\n"):
        # Only an indented line continues the item above it. A heading, a
        # re-check section header or a bare "All clear." line starts its own
        # chunk, so it is never dropped with, or keeps alive, its neighbour.
        if (_ITEM_START.match(line) or not line[:1].isspace()) and cur:
            items.append(cur)
            cur = []
        cur.append(line)
    if cur:
        items.append(cur)
    kept, dropped = [], 0
    for lines in items:
        body = "\n".join(lines)
        if (_is_item(lines[0]) and _BENIGN_VERDICT.search(body.rstrip())
                and not _ITEM_KEEP.search(body)):
            dropped += 1
            continue
        kept.append(body)
    if not dropped:
        return text
    if log:
        log("dropped %d benign roster item(s) (closing verdict all-clear / "
            "no-action, nothing proposed)" % dropped)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(kept)).strip()


# A real finding states each problem as its own itemized line -- a markdown
# bullet/numbered-list/heading line (the CONTRACT explicitly allows "- bullets"
# and short "#"/"##" headings), a line that LEADS with a **bold** term (the
# CONTRACT also allows "**bold**", and every operator triage model observed
# leads each itemized finding with a bolded alert/resource name rather than a
# dash -- confirmed live 2026-11-14, observability-triage: 5 real findings
# incl. a critical KagentFleetTaskActivityStale, each shaped
# "**Name** (details) - text." with no leading dash, all silently demoted to
# allclear by this gate before the bold-lead case was recognized here), or,
# for a reply naming more than one problem by repeating the tag instead of
# itemizing, a SECOND occurrence of the PROBLEM-class tag later in the body.
# Healthy narrative decorates neither a dash/heading NOR a leading bold term --
# a model explaining why something is fine doesn't itemize it, bold-lead it,
# or re-announce it as a problem; the ROSTER_CUT patterns above already strip
# the benign "**Not actionable:**"-style section headers this might otherwise
# collide with, before this check ever runs. Same shape as
# longhorn_verify._CHUNK_START (same line-anchored-regex discipline,
# independent module, no cross-import).
_FINDING_MARK = re.compile(r"(?m)^[ \t]*(?:[-*]\s|\d+[.)]\s|##?\s|\*\*\S)")


def is_empty_finding(body):
    """True when a PROBLEM-class reply carries no real finding once the leading
    tag line is removed. Three deterministic cases:

    1. Roster-only: <12 chars of substance left after stripping the leading tag
       line, then all markdown/punctuation/space (model emitted only a roster
       under a bare tag -- the original check this function covered).

    2. Preamble leak (confirmed live 2026-11-13, storage-triage): a full
       healthy-narrative PREAMBLE survives the roster-strip + longhorn-verify
       backstops because it sits BEFORE the roster/finding chunk those
       backstops cut away -- long enough to clear check 1, but it doesn't name
       an itemized problem at all. Example (the exact body this run emailed
       after the one real finding it led with was correctly dropped as
       confirmed-protected): "All Longhorn volumes show `lastBackupAt` around
       ... these are expected lifecycle patterns." Detect this by requiring, in
       the remainder after the leading tag is stripped, EITHER a bullet/
       numbered/heading finding line OR a second (repeated) PROBLEM-class tag.
       Neither present -> the remainder is narrative, not a finding, regardless
       of length.

    3. Bold-lead leak (CONFIRMED live 2026-11-14, observability-triage, 3
       consecutive 6h runs): a real, multi-item finding list -- including a
       CRITICAL KagentFleetTaskActivityStale -- was demoted to allclear and
       never emailed because every item was shaped "**Name** (details) -
       text." (a bold-led declarative line) rather than a dash/star/numbered
       bullet. `_FINDING_MARK` originally only recognized the latter, so
       check 2's "no finding marker" test false-positived on a genuinely
       itemized reply. Fixed by adding a `**\\S` (bold-immediately-followed-
       by-non-space) alternative to `_FINDING_MARK` -- narrowly scoped to a
       LEADING bold term, so it doesn't rescue a benign roster line (those are
       plain prose or already cut by `_ROSTER_CUT` before this check runs).

    UPDATE 2026-12-05: the TRADEOFF below is now narrowed by is_prose_finding():
    an unmarked body is kept when it carries a proposal AND a failure word and
    does not negate itself; the tag-line text is considered too.

    TRADEOFF (named, not hidden): the CONTRACT requires findings "as
    declaratives," not bulleted -- a model COULD in principle state its one
    real finding as a single un-bulleted, un-bolded, un-retagged prose
    sentence, and case 2 would then wrongly call that empty (demoted to
    allclear = silent). We accept this risk rather than fail open on it: every
    real finding observed from this fleet is already bulleted, bold-led, or
    re-tagged per-item (the CONTRACT's own markdown allowance steers that way,
    and the storage-triage PROMPT asks for one triaged write-up "for each"
    risk), while the alternative -- leaving case 2/3 undetected -- is the
    CONFIRMED, live, every-run leak this fix closes (twice now: the dash/
    heading gap on 2026-11-13, the bold-lead gap on 2026-11-14). If a genuine
    prose-only finding starts getting eaten, loosen this check (e.g. require a
    second structural/vocabulary signal before trusting it); don't revert it
    wholesale back to the open leak. Staying silent by default on ambiguous
    non-findings matches the fleet's own problems-only bias -- see
    feedback_digests_problems_only_no_allclear_roster -- but this is the one
    place that bias trades against the prime directive (never bury a REAL
    alert), so it is scoped as narrowly as the signals above allow, and false
    positives already lean toward "still sent" in the test matrix."""
    m = _TAG_RE.search(body)
    head = m.group(2) if m else ""  # text on the SAME line as the tag
    stripped = _TAG_RE.sub("", body, count=1)
    substance = re.sub(r"[\s>*_#`.\-:]+", "", stripped)
    if len(substance) < 12:
        # Nothing below the tag line. That is a bare/roster-only tag UNLESS the
        # finding itself sits on the tag line ("PROBLEM: <one paragraph>") --
        # the original check discarded the whole tag line, so a finding written
        # on it was always "empty" (the 2026-12-05 infra-triage drop).
        return not is_prose_finding(head)
    if _FINDING_MARK.search(stripped) or _TAG_RE.search(stripped):
        return False
    # No itemized marker. Before calling it narrative, test for the SHAPE of a
    # finding stated as one prose paragraph (see is_prose_finding).
    return not is_prose_finding(head + "\n" + stripped)


# SINGLE-PARAGRAPH FINDING (added 2026-12-05). Two things made a real infra-triage
# finding vanish ("roster-only under PROBLEM tag"): (1) it was written as ONE
# paragraph ON the tag line, and the check discarded the whole tag line, so
# nothing was left below it; (2) even when it started on the next line, the
# case-2 guard above treats an unmarked body as narrative (the TRADEOFF its
# docstring names). The 2026-11-13 leak that guard exists to stop is a
# healthy-narrative paragraph: it describes what is fine ("... expected
# lifecycle patterns") and proposes nothing. The two shapes separate on
# independent signals, ALL required to keep an unmarked body:
#   1. it states a PROPOSAL (the CONTRACT requires "each problem and its one
#      proposed fix"): "Next step:", "Proposed fix", "propose", "recommend", ...
#   2. it states a FAILURE (a real problem word), so a proposal wrapped around a
#      healthy description is not kept;
#   3. it does not NEGATE the proposal ("no action needed", "nothing to fix"),
#      and does not END on a benign verdict ("All clear.").
# Still dropped: bare tags, roster dumps, narration, healthy narrative -- none
# of them carries a proposal plus a failure word. Residual: a prose-only finding
# with NO proposal is still demoted (the CONTRACT requires one). It cannot be
# recovered afterwards: the reply is logged only as a fingerprint, never as text
# (test_no_reply_logging), so a demotion here is final.
_PROPOSAL = re.compile(
    r"(?i)\bnext[ \t]+step\b|\bproposed[ \t]+(?:fix|action|step|change)\b|"
    r"\bpropos(?:e|es|ed|al)\b|\brecommend(?:s|ed|ation)?\b|\bremediat\w*|"
    r"\bsuggest(?:s|ed)?\b|\bfix:|\baction:|"
    r"\bshould[ \t]+(?:be[ \t]+)?(?:restart|rais|updat|check|inspect|scal|fix|"
    r"re-?run|re-?creat|replac|drain|reboot)"
)
_FAILURE = re.compile(
    r"(?i)\b(?:fail\w*|error\w*|down|missing|stale|unreachable|unavailable|"
    r"exceed\w*|zero|crash\w*|oom\w*|degrad\w*|expir\w*|lost|dropp?\w*|"
    r"not[ \t]*(?:ready|running|scraped|established|backed|reachable|healthy|"
    r"available|responding|reporting)|mismatch\w*|saturat\w*|exhaust\w*|"
    r"lagging|behind|stuck|pending[ \t]+reboot|on[ \t]+battery)\b"
)
_NEGATED_PROPOSAL = re.compile(
    r"(?i)\b(?:no|nothing|none|not|without)\b[^.\n]{0,30}"
    r"\b(?:next[ \t]+step|action|fix|change|intervention|remediation|propos\w*)\b"
)


def is_prose_finding(text):
    """True when an UNMARKED body (no bullet/bold-lead/heading/second tag) is
    still a real finding: it proposes something, names a failure, does not
    negate its own proposal, and does not close on a benign verdict. All
    three-plus signals are required, so the healthy-narrative leak shape
    (describes what is fine, proposes nothing) stays dropped."""
    body = text.strip()
    if not body or _NEGATED_PROPOSAL.search(body):
        return False
    if _BENIGN_VERDICT.search(body):
        return False
    return bool(_PROPOSAL.search(body) and _FAILURE.search(body))

# DETERMINISTIC PREAMBLE / NARRATION STRIP. The tag regex finds the FIRST leading
# tag anywhere, so everything the model wrote BEFORE it -- an alert roster, its
# own "Let me investigate ..." working notes -- used to ship verbatim. Confirmed
# live 2026-11-21 12:02 (observability-triage): the email opened with the firing
# roster plus two "Let me check ..." paragraphs ahead of the first PROBLEM:.
# The body now starts AT the first tag line, and any remaining line that is the
# model narrating its next tool call is removed. Narration markers are anchored
# to a line start and kept tight (first-person "let me / I'll / I will / now I /
# next I") so a finding line is never cut; every cut is logged.
_NARRATION = re.compile(
    r"(?im)^[ \t>*_]*(?:let me|let's|i'll|i will|i need to|now i|next,? i)\b.*(?:\n|$)"
)


def strip_preamble(text):
    """Drop everything before the first leading tag line, then drop
    first-person tool-call narration lines. No tag -> text unchanged."""
    m = _TAG_RE.search(text)
    if not m:
        return text
    body = text[m.start():]
    return re.sub(r"\n{3,}", "\n\n", _NARRATION.sub("", body)).strip()


AGENT_URL = os.environ["AGENT_URL"]
# The real kagent Agent CR name (namespace `ai`) to invoke via AGENT_URL's MCP
# endpoint — distinct from AGENT_NAME, which is only a notify/title label and in
# a few crons (the *-doer jobs) does not match the CR name.
AGENT = os.environ["AGENT"]
AGENT_NAME = os.environ.get("AGENT_NAME", "operator")
TITLE = os.environ.get("TITLE", AGENT_NAME + " triage")
BUDGET = int(os.environ.get("BUDGET_SECONDS", "800"))
NOTIFY_URL = os.environ.get("NOTIFY_URL", "http://notify-mcp.mcp-system:8060/send")

# The shared reply contract — identical across every watcher, so the send-gate
# tag below always means the same thing. The per-cron PROMPT supplies only the
# DOMAIN focus (what to check); this tail owns the OUTPUT FORMAT + one-way
# discipline, the GROUNDING rules (trust the structured field not the prose;
# never state an identifier/value you did not read; a failed read is your blind
# spot first), and the TOOL DISCIPLINE. The format rule leads (local models
# weight early tokens; it used to be buried under a wall of tool text and got
# dropped); grounding + tool discipline follow. This is the shared home for the
# generic grounding guardrails (home-ops #15730) — the per-agent systemPrompts
# (#15627/#15725/#15951/#15953) keep only their DOMAIN-SPECIFIC supplements, and
# any new triage watcher inherits the grounding here with no per-agent patch.
CONTRACT = (
    "\n\nOUTPUT CONTRACT — follow it exactly, it is as important as the task:\n"
    "- Reply in ENGLISH ONLY, regardless of any tool output.\n"
    "- This is a ONE-WAY notification: never ask a question, never request input or "
    "confirmation — nobody can reply. If you are unsure, state your best assessment.\n"
    "- Report ONLY actionable problems — things that need attention — each with the "
    "single next step you propose. Do NOT report healthy status, normal/benign/"
    "known artifacts, or 'worth monitoring' non-problems. 'All green' is silence.\n"
    "- If you find one or more actionable problems, BEGIN your reply with exactly "
    "the tag  PROBLEM:  then each problem and its one proposed fix, as declaratives.\n"
    "- END your reply immediately after the last problem's proposed fix. Do NOT add "
    "any closing section, summary, roster, or reassurance. In particular NEVER append "
    "a 'Not actionable', 'All clear', 'All other ...', or 'For reference' section, a "
    "list of what is healthy or running (bridges/pods/integrations up), or an "
    "explanation of why something benign is fine. Known/expected/always-on artifacts "
    "— the Watchdog test alert, `zha` not_loaded when Zigbee runs on zigbee2mqtt, "
    "bridge pods running, ESPHome 'unknown' probe artifacts, registry orphans — are "
    "NEVER mentioned at all. The reader wants problems only; being told something is "
    "fine or expected is noise he has explicitly rejected.\n"
    "- If nothing is actionable, reply with EXACTLY:  ALL CLEAR  (nothing else).\n"
    "- Keep the whole reply under 900 characters. Light markdown is fine (**bold**, "
    "`code`, `- bullets`, short `#`/`##` headings, [links](url)) — no tables, no "
    "images; it is rendered into a themed HTML email.\n"
    "GROUNDING — every finding must rest on something you READ this run, not "
    "recalled or inferred:\n"
    "- Trust the STRUCTURED field, not the prose. A status condition's truth is "
    "its `.status` (mind polarity: a `Missing*`/`*Error`/`Conflicting*` type "
    "fires only on `.status: \"True\"`; `False` is HEALTHY — do not surface it), "
    "never its descriptive `.message`.\n"
    "- Never state an identifier or value you did not read from a live object or "
    "query THIS run — a config key, parameter, port, entity_id, count, endpoint, "
    "or metric number. If it is not in something you actually read, it does not "
    "exist: say so, never invent one to make a finding concrete, and never "
    "propose a fix that edits or restarts a target whose existence you have not "
    "confirmed.\n"
    "- An empty or failed read is YOUR blind spot first, an outage second — far "
    "more often a wrong or retired resource/metric name, or a transient, than a "
    "real down. Confirm the live name before calling anything missing.\n"
    "TOOL DISCIPLINE: keep every tool call TARGETED — scope to specific namespaces/"
    "resources with small limits; never dump all namespaces or request full "
    "unfiltered lists (large responses accumulate in your context and can overflow "
    "and abort this run; a narrow query that returns beats a broad one that never "
    "does). If a tool errors, times out, or returns a 4xx/5xx, treat THAT tool as "
    "unavailable: note it in ONE short line (which tool + status) and CONTINUE with "
    "your remaining tools — do not retry it more than once, do not paste the raw "
    "error, do not stop early. Base your conclusion on the tools that returned; if a "
    "genuinely important signal is unreachable because every relevant tool failed, "
    "report THAT as a problem (which tool / service / datasource failed and what you "
    "checked)."
)

# Prepended to the prompt on the single retry after an unproductive first reply.
# It used to end "Output only that report", which a fresh Session (no prior tool
# results) read as "skip the tools": the 2026-11-30 network retry wrote a full
# PROBLEM report in 7 s with zero tool calls. The grounding gate in main() is
# the enforcement; this wording just stops inviting it.
RETRY_PREFACE = (
    "NOTE: an earlier attempt this run returned no usable report. Do NOT ask any "
    "question or request input. Reply in English only. Run your targeted read-only "
    "tool checks again first: a report not based on tool results read in THIS "
    "conversation is discarded. Then begin your reply with exactly PROBLEM: (then "
    "each actionable problem and its one proposed fix) or exactly ALL CLEAR if "
    "nothing is actionable.\n\n"
)


# Prepended on the single re-ask after a probable overflow (a bare 400; see
# a2a_client.is_probable_overflow). The re-ask is a fresh Session, so it starts
# from an empty context; this keeps it from repeating the oversized call.
OVERFLOW_PREFACE = (
    "NOTE: an earlier attempt this run was aborted because one tool response was "
    "too large for your context window. Do NOT list resources across all "
    "namespaces, do NOT request json/yaml output for listings, and aggregate "
    "every PromQL query (count by / topk). Query one namespace or one named "
    "object at a time. For ha_* tools make ONE call per turn, pass fields / "
    "limit / result_fields, and never request diagnostics or full detail.\n\n"
)


def log(m):
    print(m, flush=True)


# GROUNDING GATE. A PROBLEM reply from a turn that made ZERO tool calls read
# nothing this run, so every figure in it is invented. Seen live 2026-11-30
# (network-triage): the first pass overflowed its context on an all-namespace
# Service dump and came back empty; the corrective re-ask runs in a FRESH
# Session (call_agent's per-call message_id nonce) with no tool results, and the
# model answered in 7 s with no tool calls — BGP "MissingAuthSecret True",
# "Omada listDevices returned 0 devices" (it returned 12), "NetBox no response"
# (never called). Every claim false; the tag gate emailed it. FAIL OPEN: only a
# turn POSITIVELY read back as zero calls is suppressed; unknown (missing ids,
# get_session failure, clipped turn) sends as before.
def is_ungrounded(turn, tool_calls=None):
    n = (tool_calls or a2a_client.turn_tool_calls)(
        AGENT_URL, (turn or {}).get("session_id"), (turn or {}).get("task_id"))
    if n is None:
        log("grounding: tool-call count unavailable — not gating (fail-open)")
        return False
    log("grounding: replying turn made %d tool call(s)" % n)
    return n == 0


def gate_body(text, recheck=False):
    """Deterministic backstops applied to everything that can be mailed: drop
    any trailing healthy/"not actionable" roster the model appended despite the
    contract (adherence wall), then any roster written as ordinary benign list
    items, then the per-domain verifiers the cron opted into. recheck=True: the
    body holds RECHECK items (one-line notes), which the cilium verifiers
    match on subject alone; their Prometheus checks are unchanged."""
    body = strip_benign_items(strip_roster(strip_preamble(text)), log=log)
    if os.environ.get("LONGHORN_VERIFY_BACKUPS") == "true":
        body = longhorn_verify.suppress_confirmed(body, log=log)
    if os.environ.get("CILIUM_VERIFY_FLOWS") == "true":
        body = cilium_verify.suppress_false_exhaustion(body, log=log,
                                                       recheck=recheck)
    if os.environ.get("CILIUM_VERIFY_BGP") == "true":
        body = cilium_verify.suppress_false_bgp_auth(body, log=log)
    if os.environ.get("CILIUM_VERIFY_BGP_ROUTES") == "true":
        body = cilium_verify.suppress_false_bgp_routes(body, log=log,
                                                       recheck=recheck)
    if os.environ.get("CILIUM_VERIFY_BGP_ADVERTISED") == "true":
        body = cilium_verify.suppress_false_bgp_advertised(body, log=log)
    if os.environ.get("OMADA_VERIFY_LOAD") == "true":
        body = cilium_verify.suppress_false_device_load(body, log=log)
    if os.environ.get("OMADA_VERIFY_CLIENTS") == "true":
        body = cilium_verify.suppress_false_client_count(body, log=log)
    if os.environ.get("CILIUM_VERIFY_ZERO_REPLICAS") == "true":
        body = cilium_verify.suppress_false_zero_replica_routes(body, log=log)
    if os.environ.get("OBS_VERIFY") == "true":
        body = observability_verify.verify(body, log=log)
    if os.environ.get("HA_VERIFY") == "true":
        body = ha_verify.verify(body, log=log)
    if os.environ.get("INFRA_VERIFY") == "true":
        body = infra_verify.verify(body, log=log)
    return body


def _record(entity, key, kind, run, item=None):
    """Append one recheck event. With RECHECK_SUMMARY_CHARS set (infra only,
    see recheck.py) the record also carries a scrubbed summary of the finding
    and, for an auto-hashed key, a readable slug."""
    summary = slug = None
    limit = recheck.summary_limit()
    if limit and item:
        # Scrub the whole line first so an address straddling the cut can't
        # survive half-matched, then cut.
        clean, _n = scrub.scrub(" ".join((item.get("desc") or "").split()))
        summary = recheck.summarize(clean, limit)
        slug = recheck.slug(clean) if key.startswith("auto-") else None
    try:
        ok = memory_mcp_client.append_observation(
            entity, recheck.event(key, kind, run, summary=summary, slug=slug),
            "triage_recheck", "ops", "triage-" + AGENT_NAME)
    except Exception as e:  # noqa: BLE001 — the store is best-effort
        ok = False
        log("recheck: memory-mcp write failed (%s)" % type(e).__name__)
    if not ok:
        log("recheck: could not record %s for one item" % kind)


def _prom_query():
    """Instant-query callable for the recheck, or None without PROM_URL."""
    url = os.environ.get("PROM_URL", "").rstrip("/")
    if not url:
        return None
    return lambda expr: observability_verify._query(url, expr)


def _alertmanager_active(url, name, timeout=10):
    """Label sets of `name`'s instances Alertmanager does not suppress (neither
    silenced nor inhibited). Raises on any transport or shape error."""
    params = urllib.parse.urlencode({
        "active": "true", "silenced": "false", "inhibited": "false",
        "filter": 'alertname="%s"' % name})
    with urllib.request.urlopen(url + "/api/v2/alerts?" + params,
                                timeout=timeout) as r:
        data = json.loads(r.read().decode("utf-8", "replace"))
    if not isinstance(data, list):
        raise ValueError("alertmanager returned %s" % type(data).__name__)
    return [a.get("labels") or {} for a in data
            if (a.get("status") or {}).get("state") != "suppressed"]


def _alertmanager_live():
    """Suppression lookup for the recheck (recheck.alert_verdict's `live`), or
    None without ALERTMANAGER_URL. A failed lookup logs and returns None for
    that alert, so its verdict falls back to ALERTS alone and still mails."""
    url = os.environ.get("ALERTMANAGER_URL", "").rstrip("/")
    if not url:
        return None

    def live(name):
        try:
            return _alertmanager_active(url, name)
        except Exception as e:  # noqa: BLE001 -- fail open, never hide
            log("recheck: alertmanager query failed (%s) — silences not "
                "applied" % type(e).__name__)
            return None
    return live


def _ha_verdict(item, since):
    if since is None or os.environ.get("HA_VERIFY") != "true":
        return None
    return ha_verify.recheck_verdict(item.get("text") or item["desc"], since)


def _infra_verdict(item):
    if os.environ.get("INFRA_VERIFY") != "true":
        return None
    return infra_verify.recheck_verdict(item.get("text") or item["desc"])


def gate_recheck_items(items):
    """Drop RECHECK-origin items the cilium verifiers already disprove, before
    the wait. Without this, a claim the agent wrote under both tags lost its
    PROBLEM copy to a verifier and its RECHECK copy was re-asked and mailed
    (2026-12-12 07:01 ET). Only these verifiers run here: they read windowed
    Prometheus data (flows with extra headroom), so their answer now holds
    after the wait. Everything else in gate_body judges instant state (pending
    alerts, HA entities) and stays after the wait, in recheck_mail. An item is
    dropped only when a verifier removed it; logs carry a count, never the
    item's key or text."""
    flows = os.environ.get("CILIUM_VERIFY_FLOWS") == "true"
    routes = os.environ.get("CILIUM_VERIFY_BGP_ROUTES") == "true"
    advertised = os.environ.get("CILIUM_VERIFY_BGP_ADVERTISED") == "true"
    zero = os.environ.get("CILIUM_VERIFY_ZERO_REPLICAS") == "true"
    clients = os.environ.get("OMADA_VERIFY_CLIENTS") == "true"
    if not (flows or routes or advertised or zero or clients):
        return items
    kept, dropped = [], 0
    for it in items:
        if it.get("origin") != "problem":
            body = "PROBLEM:\n- " + it["desc"]
            out = body
            if flows:
                out = cilium_verify.suppress_false_exhaustion(
                    out, log=log, recheck=True)
            if routes:
                out = cilium_verify.suppress_false_bgp_routes(
                    out, log=log, recheck=True)
            if advertised:
                out = cilium_verify.suppress_false_bgp_advertised(
                    out, log=log)
            if zero:
                out = cilium_verify.suppress_false_zero_replica_routes(
                    out, log=log)
            if clients:
                out = cilium_verify.suppress_false_client_count(out, log=log)
            if it["desc"].strip() not in out:
                dropped += 1
                continue
        kept.append(it)
    if dropped:
        log("recheck: dropped %d RECHECK item(s) before the wait — "
            "contradicted by cilium-verify" % dropped)
    return kept


def run_recheck(items, delay, per_call, since=None):
    """Record, wait, re-check, and return (mail, counts).

    mail is [(item, status)] for the items to mail, in input order: "present"
    (still there after the wait) or "recurring" (present, and flagged
    RECHECK_RECUR_THRESHOLD+ times in RECHECK_RECUR_DAYS). Only a "present"
    verdict is ever mailed: cleared items and items nothing could re-check
    (inconclusive, either origin) are not returned, they fail CLOSED and the
    next sweep covers a real problem (2026-12-13, Rob: no forced mail).
    Recurrence alone never mails; a recurring item takes the same re-check as
    any other. Each item is answered by the first deterministic source that
    knows (live HA state when HA_VERIFY is on, then live ALERTS), and only the
    rest are re-asked. `since` is when the sweep ran."""
    entity = recheck.entity_name(AGENT_NAME)
    run = recheck.run_id()
    threshold = int(os.environ.get("RECHECK_RECUR_THRESHOLD", "3"))
    days = int(os.environ.get("RECHECK_RECUR_DAYS", "7"))
    try:
        history = memory_mcp_client.get_observations(entity)
    except Exception as e:  # noqa: BLE001
        history = None
        log("recheck: memory-mcp read failed (%s)" % type(e).__name__)
    if history is None:
        log("recheck: history unavailable — recurrence not counted this run")

    counts = {"cleared": 0, "present": 0, "silenced": 0, "recurring": 0,
              "inconclusive": 0}
    recurring_keys = set()
    for it in items:
        n = recheck.prior_flags(history, it["key"], run, days) or 0
        _record(entity, it["key"], "flagged", run, it)
        if n + 1 >= threshold:
            # Recorded, but not a mail trigger and not a count reset: only a
            # mailed outcome resets, so a recurring item that clears keeps
            # counting and is simply re-checked again next sweep.
            recurring_keys.add(it["key"])
            _record(entity, it["key"], "recurrence", run, it)
    counts["recurring"] = len(recurring_keys)

    present = []
    if items:
        minutes = max(1, delay // 60)
        log("recheck: %d item(s) flagged possibly transient — re-checking in %ds"
            % (len(items), delay))
        time.sleep(delay)
        # HA entities are answered from live HA state, named alerts from live
        # ALERTS; only the rest are re-asked.
        verdicts, ask = {}, []
        query = _prom_query()
        live = _alertmanager_live()
        n_ha = n_infra = 0
        for it in items:
            v = _ha_verdict(it, since)
            if v:
                n_ha += 1
            else:
                v = _infra_verdict(it)
                if v:
                    n_infra += 1
            if not v and query:
                try:
                    v = recheck.item_verdict(it, query, live)
                except Exception as e:  # noqa: BLE001 -- fall back to the agent
                    log("recheck: alert query failed (%s)" % type(e).__name__)
            if v:
                verdicts[it["key"]] = v
            else:
                ask.append(it)
        if n_ha:
            log("recheck: %d item(s) answered from live HA state" % n_ha)
        if n_infra:
            log("recheck: %d item(s) answered from live UPS battery state" % n_infra)
        if len(verdicts) > n_ha + n_infra:
            log("recheck: %d item(s) answered from live alert state"
                % (len(verdicts) - n_ha - n_infra))
        if ask:
            text, state, turn = a2a_client.call_agent_detail(
                AGENT_URL, AGENT, recheck.recheck_prompt(ask, minutes),
                budget=per_call, message_id="triage-cron-recheck")
            # A failed task can still carry narration text; only a completed,
            # grounded, English reply is parsed.
            if (state != "completed" or not text or is_non_english(text)
                    or is_ungrounded(turn)):
                verdicts.update({it["key"]: None for it in ask})
                log("recheck: no usable re-check reply (state=%s) — treating %d "
                    "item(s) as inconclusive" % (state, len(ask)))
            else:
                verdicts.update(recheck.parse_verdicts(text, ask))
        for it in items:
            v = verdicts.get(it["key"])
            kind = v or "inconclusive"
            counts[kind] += 1
            _record(entity, it["key"], kind, run, it)
            if v == "present":
                present.append(it)
        if counts["silenced"]:
            log("recheck: %d item(s) not mailed — every firing instance is "
                "silenced or inhibited in Alertmanager" % counts["silenced"])
        if counts["inconclusive"]:
            log("recheck: %d inconclusive item(s) not mailed — the next sweep "
                "covers a real problem" % counts["inconclusive"])

    mail = [(it, "recurring" if it["key"] in recurring_keys else "present")
            for it in present]
    log("RECHECK_RESULT cleared=%(cleared)d present=%(present)d "
        "silenced=%(silenced)d recurring=%(recurring)d inconclusive=%(inconclusive)d agent=" % counts
        + AGENT_NAME)
    return mail, counts


def recheck_mail(mail):
    """The one flat mail list for run_recheck's output. PROBLEM-origin items
    were gated before the wait and keep their text; RECHECK-origin items are
    gated now. A recurring item carries an inline marker; there are no
    section headers (2026-12-11, Rob). Every item here was confirmed present
    by the re-check: nothing is mailed unconfirmed (2026-12-13)."""
    threshold = int(os.environ.get("RECHECK_RECUR_THRESHOLD", "3"))
    days = int(os.environ.get("RECHECK_RECUR_DAYS", "7"))
    marker = {
        "recurring": "_(recurring: flagged %d+ times in %d days)_" % (threshold, days),
    }
    out, transient = [], []
    for it, st in mail:
        if it.get("origin") == "problem":
            line = recheck.as_bullet(recheck.drop_stale_recheck_note(it["text"]))
            out.append(line + (" " + marker[st] if st in marker else ""))
        else:
            transient.append("- " + recheck.drop_stale_recheck_note(it["desc"])
                             + (" " + marker[st] if st in marker else ""))
    if transient:
        gated = gate_body("PROBLEM:\n" + "\n".join(transient), recheck=True)
        if not is_empty_finding(gated):
            out.append(recheck.strip_tag(gated))
    return "\n".join(l for l in out if l.strip())


def _post(url, data, ctype, timeout=30):
    req = urllib.request.Request(url, data=data, headers={"Content-Type": ctype})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.getcode()


def notify_email(subject, body):
    # Common send path for every triage watcher: scrub internal addresses once,
    # here, AFTER the finding gate (so an address-only finding is still sent).
    # Only the count is logged -- never the raw text.
    subject, n_s = scrub.scrub(subject)
    body, n_b = scrub.scrub(body)
    if n_s + n_b:
        log("scrubbed %d internal address/host reference(s) from the outgoing mail"
            % (n_s + n_b))
    data = json.dumps({"subject": subject, "body": body, "agent": AGENT_NAME}).encode()
    code = _post(NOTIFY_URL, data, "application/json")
    log("problem emailed (HTTP %s)" % code)


def main():
    base = (os.environ.get("PROMPT_OVERRIDE") or os.environ["PROMPT"]).strip()
    # Opt-in (storage-triage): hand the agent a runner-computed Longhorn backup
    # recency table instead of letting it list every Backup CR into its context.
    if os.environ.get("LONGHORN_BACKUP_DIGEST") == "true":
        base += "\n\n" + longhorn_digest.digest_text(log=log)
    day = datetime.date.today().isoformat()
    # Transient recheck (resources/recheck.py) is opt-in per cron. Off, the
    # contract and the gate are exactly as before.
    recheck_delay = int(os.environ.get("RECHECK_DELAY_SECONDS", "0") or 0)
    contract = CONTRACT + (recheck.CONTRACT_TAIL if recheck_delay > 0 else "")
    prompt_first = base + contract
    prompt_retry = RETRY_PREFACE + base + contract

    # Per-call budget. The two ADHERENCE attempts (first + one corrective re-ask)
    # SPLIT the budget, so their combined wall time stays ≤ BUDGET.
    per_call = max(60, int(BUDGET * 0.5))

    # BACKEND REQUEUE WINDOW. When the agent can't reach its model (GPU busy/down,
    # LiteLLM rolling) the run is NOT dropped: we back off and re-ask the SAME agent
    # until the GPU model is serving again or this window is spent. The job's
    # activeDeadlineSeconds must exceed BACKEND_RETRY_SECONDS + BUDGET (the triage
    # CronJobs set 2100 for a 900s window + 800s budget + slack). Default 900s =
    # spans a short rollout/cold-start/VRAM-thrash blip; a longer GPU outage runs
    # the window out, emits a terminal `error`, and the next 6h sweep retries.
    backend_window = int(os.environ.get("BACKEND_RETRY_SECONDS", "900"))
    deadline = time.monotonic() + backend_window
    backoff = 20

    # Act on the first PRODUCTIVE reply, then emit ONE machine-parseable
    # `TRIAGE_RESULT=` line. Productive: sent (problem emailed) / allclear (nothing
    # actionable). Unproductive and SILENT (a watcher must never notify just because
    # it couldn't conclude): empty (reachable but slow/non-terminal), malformed
    # (reachable but broke the tag contract — local-model drift), ungrounded (a
    # PROBLEM reply from a turn with zero tool calls), overflow (the sweep outgrew
    # the model's context window), error (backend/GPU unavailable through the
    # whole requeue window). Only `error` and `overflow`, each recurring, alert —
    # see the kagent-triage LogQL rules; empty/malformed stay log-only.
    result = None
    drift_retry_used = False
    overflow_retry_used = False
    mail_body = None    # gated PROBLEM body (recheck off), or recheck's output
    rc_items = []       # items to re-check: PROBLEM (recheck on) + RECHECK
    sweep_at = None     # when the productive sweep started, for the HA re-check
    # Log BEFORE the long blocking agent call so Vector has a non-empty file
    # to ship even if the pod is killed mid-call (same fix as
    # warren_plan_refresh.py). Fixed vocabulary, no figures.
    log("triage: invoking agent=%s budget=%ds per call, backend window=%ds"
        % (AGENT, per_call, backend_window))
    while True:
        prompt = prompt_retry if drift_retry_used else prompt_first
        if overflow_retry_used and not drift_retry_used:
            prompt = OVERFLOW_PREFACE + prompt_first
        mid = ("triage-cron-retry" if (drift_retry_used or overflow_retry_used)
               else "triage-cron")
        sweep_at = datetime.datetime.now(datetime.timezone.utc)
        text, state, turn = a2a_client.call_agent_detail(
            AGENT_URL, AGENT, prompt, budget=per_call, message_id=mid)

        # Context-window overflow: the backend is serving, but this sweep's prompt
        # plus tool output does not fit the model. Neither requeueing nor the
        # corrective re-ask can help (the same sweep overflows again), and calling
        # it `error` would page KagentTriageGpuUnavailable / KubeJobFailed with the
        # wrong cause. Its own result; sustained overflow alerts on its own rule
        # (KagentTriageContextOverflow, observability/loki/app/configmap.yaml).
        #
        # A bare 400 (a2a_client.is_probable_overflow) is the same failure with the
        # overflow text stripped by kagent. A fresh Session usually picks narrower
        # calls, so that weaker signal gets ONE re-ask with OVERFLOW_PREFACE before
        # it is reported as overflow (2026-12-12: 3 of 4 such re-asks recovered).
        if a2a_client.is_context_overflow(text, state):
            result = "overflow"
            log("context window exceeded (state=%s) — the sweep outgrew the model's "
                "window; not requeuing or re-asking (same prompt overflows again)"
                % state)
            break
        if a2a_client.is_probable_overflow(text, state):
            if not overflow_retry_used and not drift_retry_used:
                overflow_retry_used = True
                # The re-ask is a fresh call that needs its own per-call budget even
                # when the overflow landed at the end of the backend window
                # (2026-12-13: the 400 arrived with ~0s left, so a single slow
                # model call on the re-ask spent the window and logged `error`).
                deadline = max(deadline, time.monotonic() + per_call + 30)
                log("bare 400 from the model call (state=%s) — probable context "
                    "overflow; re-asking once with the bounded-output preface" % state)
                continue
            result = "overflow"
            log("bare 400 from the model call again (state=%s) — reporting as "
                "context overflow; not requeuing" % state)
            break

        # Missing GPU / unreachable model backend → requeue: wait and retry the same
        # agent until the model is back or the window is spent.
        if a2a_client.is_backend_unavailable(text, state):
            remaining = int(deadline - time.monotonic())
            if remaining <= 0:
                result = "error"
                log("backend/model unavailable (state=%s) and the %ds requeue "
                    "window is spent — giving up this cycle (error); next sweep "
                    "retries" % (state, backend_window))
                break
            wait = min(backoff, max(1, remaining))
            log("backend/model unavailable (state=%s) — GPU likely busy/down; "
                "requeuing, retry in %ds (%ds of window left)" % (state, wait, remaining))
            time.sleep(wait)
            backoff = min(backoff * 2, 120)
            continue

        if not text:
            # Reached the backend but no usable text — slow / non-terminal agent.
            result = "empty"
            log("no agent text (state=%s)" % state)
        else:
            log("----- %s (state=%s) -----" % (TITLE, state))
            # Fingerprint only: the reply may be Restricted-tier (e.g. the posture
            # digest) and stdout ships to Loki. Deliverable text goes by email.
            log("reply %s" % a2a_client.fingerprint(text))
            # Positive gate: only output whose leading tag is recognised may reach
            # the sink. Untagged garbage / wrong-language strings classify as None →
            # malformed → silent, so a bad run can NEVER notify. A CJK-bearing reply
            # is forced to None here so even a correctly English-tagged-but-
            # non-English-bodied finding is held back (English-only; re-asked once).
            problem_text, items = text, []
            if recheck_delay > 0:
                problem_text, items = recheck.split(text)
            if is_non_english(text):
                tag = None
                items = []
                log("non-English reply (CJK detected) — English-only contract "
                    "violated; not notifying")
            else:
                tag = classify_tag(problem_text)
                if tag is None and items:
                    tag = "recheck-only"
            if (tag == "problem" or items) and is_ungrounded(turn):
                result = "ungrounded"
                log("PROBLEM/RECHECK reply made zero tool calls (session %s task %s) — "
                    "nothing in it was read this run; not notifying"
                    % (turn.get("session_id"), turn.get("task_id")))
            elif tag in ("allclear", "recheck-only"):
                result = "allclear"
                rc_items = items
                if not items:
                    log("ALL CLEAR — nothing sent")
            elif tag == "problem":
                # Deterministic backstop: drop any trailing healthy/"not actionable"
                # roster the model appended despite the contract (adherence wall),
                # then any roster written as ordinary benign list items.
                body = gate_body(problem_text)
                rc_items = items
                body, n_dup = recheck.drop_rechecked(body, items)
                if n_dup:
                    log("dropped %d PROBLEM item(s) also listed under RECHECK — "
                        "the re-check decides those" % n_dup)
                if is_empty_finding(body):
                    # Nothing but a roster under a bare tag → nothing actionable.
                    result = "allclear"
                    if items:
                        log("PROBLEM body empty after strip; %d RECHECK item(s) "
                            "still go to re-check" % len(items))
                    else:
                        log("PROBLEM body empty after strip — nothing "
                            "actionable; not notifying")
                else:
                    result = "sent"
                    if body != text:
                        log("stripped preamble/narration/roster (%d -> %d chars)"
                            % (len(text), len(body)))
                    if recheck_delay > 0:
                        # Every finding is re-checked, not only RECHECK ones
                        # (2026-12-11, Rob): nothing is mailed unconfirmed.
                        rc_items = recheck.problem_items(body) + items
                    else:
                        mail_body = body
            else:
                result = "malformed"
                log("no PROBLEM:/ALL CLEAR tag — malformed agent output, not notifying")
                log("malformed reply withheld from log (%s)" % a2a_client.fingerprint(text))

        if result in ("allclear", "sent"):
            break  # productive — done
        # Unproductive but the backend WAS reachable (adherence miss, not a GPU
        # outage): re-ask ONCE with a corrective preface, then give up silently.
        if not drift_retry_used and not overflow_retry_used:
            drift_retry_used = True
            log("unproductive (%s), backend reachable — re-asking once with corrective preface" % result)
            continue
        break

    # Re-check: wait, re-check every item, and mail only what persisted, as one
    # flat list in one mail.
    rc_items = gate_recheck_items(rc_items)
    if rc_items:
        mail, counts = run_recheck(rc_items, recheck_delay, per_call,
                                   since=sweep_at)
        mail_body = recheck_mail(mail) if mail else None
        if mail_body:
            result = "sent"
        elif counts["cleared"] or result == "sent":
            result = "cleared"
    if mail_body:
        # The protocol tag is for the gate, not the reader.
        notify_email("%s — %s" % (TITLE, day), recheck.strip_tag(mail_body))

    log("TRIAGE_RESULT=%s agent=%s" % (result, AGENT_NAME))
    # Vikunja #88 / home-ops#15855-#15856: during the ~42h kagent 1.0 ATE
    # cutover outage, every triage CronJob exited 0 (Complete) despite every
    # tool/model call failing -- `kube_cronjob_status_last_successful_time`
    # never caught it, and the ONLY existing signal (the Loki-based
    # KagentTriageGpuUnavailable alert, observability/loki/app/configmap.yaml)
    # depends on these logs actually reaching Loki, which is exactly the path
    # found broken separately (project_loki_namespace_label_missing / the
    # vector-aggregator:6000 CNP gap fixed alongside this PR) -- a single log
    # pipeline outage would have silenced BOTH signals at once. Exit non-zero
    # ONLY on the one terminal state the module's own docstring already calls
    # "the one thing worth paging on": `error` (backend/model unreachable
    # through the full BACKEND_RETRY_SECONDS requeue window, i.e. GPU down
    # AND already retried). This gives Job status
    # (`kube_cronjob_status_last_successful_time` + the existing cluster-wide
    # KubeJobFailed alert) an independent, Loki-free path to the same signal.
    # Deliberately NOT done for allclear/sent (success) or empty/malformed
    # (the adherence-wall self-heals next sweep by design -- see the module
    # docstring's "Why this replaces the old inline curl|jq shell block":
    # exiting 1 on those reintroduces the exact KubeJobFailed flap this
    # rewrite removed).
    return 1 if result == "error" else 0


if __name__ == "__main__":
    sys.exit(main())
