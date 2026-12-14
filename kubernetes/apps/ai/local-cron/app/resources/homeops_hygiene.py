#!/usr/bin/env python3
"""homeops-operator weekly repo-hygiene digest (local-cron, kagent tier).

Invokes the in-cluster `homeops-operator` kagent agent over the shared, tested
a2a_client (kagent-controller.ai:8083/mcp, invoke_agent) and asks it to sweep the
home-ops repo + live cluster for hygiene issues (see the cron's PROMPT for the
four areas), then delivers the ranked digest to Rob as a themed HTML email via
notify-mcp (/send) -- the same private, recipient-locked sink the sibling
local-cron digests use.

Replaces the inline `curl | jq` raw-A2A glue that called the dead kagent-1.0
per-agent endpoint (`http://homeops-operator.ai:8080/`), removed when kagent's
ATE rewrite retired per-agent Services. See a2a_client's module docstring for
why: the only invocation surface left is the controller's own MCP endpoint.
Moving onto a2a_client also fixes a second bug this job carried independently
of the dead endpoint -- a FIXED `messageId` ("homeops-hygiene-cron") pins an
eternal stale Session once one exists; a2a_client appends a per-run nonce so
every weekly run gets a fresh Session that resolves current config.

This is NOT triage_run.py: this job's own prompt is the complete output
contract (format, ALL CLEAR sentinel, the FYI: tag) -- it does not share
triage_run's PROBLEM:/ALL CLEAR vocabulary, so this runner owns a small gate of
its own rather than stacking a second, conflicting contract on top. Mirrors the
shape of arnold_queue_check.py / crusher_review.py (dedicated gate + runner-
owned email send), not the generic triage harness.

Gate (tags must lead a line, optionally behind light markdown):
  ALL CLEAR                                -> silent, nothing sent
  FYI: (and not ALL CLEAR)                 -> one themed HTML email of the
                                              findings AFTER the tag only,
                                              minus no-action bullets
  FYI: whose bullets ALL say no change     -> silent (allclear)
  anything else (untagged / malformed /
  a bare FYI: with no findings)            -> silent, logged, never emailed

Why only after the tag: the kagent reply carries every text turn of the run, so
the agent's tool-call narration ("Let me check the konflate release notes...")
and any stray pre-tag prose sit above the FYI: line. The old gate matched FYI:
anywhere and mailed the whole reply -- the 2026-12-14 digest was ~25 narration
lines before the first finding, and the 3800-char cap then cut the findings
off. Same shape as triage_run.strip_preamble.

Data classification: findings are Internal-tier repo + live-cluster state
(public repo paths, apiVersions, schema status) -- notify-mcp's recipient-lock
to Rob is the only sink.

Env: AGENT_URL AGENT AGENT_NAME PROMPT
     [TITLE=homeops hygiene] [BUDGET_SECONDS=1700]
     [NOTIFY_URL=http://notify-mcp.mcp-system:8060/send]
"""
import datetime
import json
import os
import re
import sys
import urllib.request

import a2a_client
from english_gate import is_non_english

AGENT_URL = os.environ["AGENT_URL"]
# The real kagent Agent CR name (namespace `ai`) to invoke via AGENT_URL's MCP
# endpoint -- distinct from AGENT_NAME (notify/title label only).
AGENT = os.environ["AGENT"]
AGENT_NAME = os.environ.get("AGENT_NAME", "homeops-operator")
TITLE = os.environ.get("TITLE", "homeops hygiene")
# Per attempt; the job's activeDeadlineSeconds (3600) covers two attempts, so
# this client-side timeout fires first on each and exits cleanly, matching the
# old curl --max-time 1700 ceiling.
BUDGET = int(os.environ.get("BUDGET_SECONDS", "1700"))
NOTIFY_URL = os.environ.get("NOTIFY_URL", "http://notify-mcp.mcp-system:8060/send")
# Email body ceiling; the cut lands on a line boundary so a finding is never
# truncated mid-bullet.
MAX_BODY = 3800

_ALL_CLEAR_RE = re.compile(r"(?im)^[ \t>*_#`]*ALL[ \t]+CLEAR\b")
_FYI_RE = re.compile(r"(?m)^[ \t>*_#`]*FYI:[*_ \t]*")
# First-person tool-call narration the model can still interleave AFTER the tag.
# Anchored to a line start, and `-` is not an allowed lead-in, so a `- **path**`
# finding bullet is never cut.
_NARRATION = re.compile(
    r"(?im)^[ \t>*_]*(?:(?:now|next|ok(?:ay)?),? )?"
    r"(?:let me|let's|i'll|i will|i need to|i have|i've|i see)\b.*(?:\n|$)"
)


def extract_digest(text):
    """The findings after the first line-leading FYI: tag, minus narration
    lines. '' when there is no tag or nothing follows it."""
    m = _FYI_RE.search(text)
    if not m:
        return ""
    body = _NARRATION.sub("", text[m.end():])
    return re.sub(r"\n{3,}", "\n\n", body).strip()


# A finding bullet the agent itself says needs no change -- what the whole
# 2026-12-14 digest was ("workaround X not yet retireable -> wait"). The prompt
# forbids these too; this is the backstop. Narrow on purpose: only phrases that
# negate the item, so a real finding is never dropped.
_NO_ACTION = re.compile(
    r"(?i)\bnot (?:yet )?retir(?:e|ea)?able\b"
    r"|\bcondition (?:is )?not (?:yet )?met\b"
    r"|\bno action (?:is )?(?:needed|required)\b"
    r"|\bnothing to (?:do|change)\b"
)
_ITEM = re.compile(r"^[ \t]*[-*+][ \t]+")
_HEADING = re.compile(r"^[ \t]*#")


def drop_no_action(digest):
    """Remove finding bullets (with their continuation lines) that state they
    need no change, then any heading left with no bullets under it.
    Returns (text, dropped_count, kept_count)."""
    blocks = []  # [kind, [lines]]
    for ln in digest.splitlines():
        if _ITEM.match(ln):
            blocks.append(["item", [ln]])
        elif _HEADING.match(ln):
            blocks.append(["head", [ln]])
        elif ln.strip() and blocks and blocks[-1][0] == "item":
            blocks[-1][1].append(ln)
        else:
            blocks.append(["text", [ln]])

    dropped = 0
    kept = []
    for kind, lines in blocks:
        if kind == "item" and _NO_ACTION.search(" ".join(lines)):
            dropped += 1
            continue
        kept.append((kind, lines))

    out = []
    for i, (kind, lines) in enumerate(kept):
        if kind == "head" and dropped:
            rest = [k for k, _ in kept[i + 1:]]
            nxt = rest.index("head") if "head" in rest else len(rest)
            if "item" not in rest[:nxt]:
                continue
        out.extend(lines)
    text = re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()
    return text, dropped, sum(1 for k, _ in kept if k == "item")


def cap(text, limit=MAX_BODY):
    """Trim to `limit` chars at the last line break inside it."""
    if len(text) <= limit:
        return text
    cut = text.rfind("\n", 0, limit)
    return text[:cut if cut > 0 else limit].rstrip()


def log(m):
    print(m, flush=True)


def notify_email(subject, body):
    """POST a themed HTML email through notify-mcp's /send route. No auth: notify-mcp
    holds the recipient-lock, so this can only ever email Rob."""
    data = json.dumps({"subject": subject, "body": body, "agent": AGENT_NAME}).encode()
    req = urllib.request.Request(NOTIFY_URL, data=data, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.getcode()


def main():
    prompt = os.environ["PROMPT"].strip()
    day = datetime.date.today().isoformat()

    # Log BEFORE the long blocking agent call so Vector has a non-empty file
    # to ship even if the pod is killed mid-call (same fix as
    # warren_plan_refresh.py). Fixed vocabulary, no figures.
    log("homeops-hygiene: invoking agent=%s budget=%ds" % (AGENT, BUDGET))
    text, state = a2a_client.call_agent(
        AGENT_URL, AGENT, prompt, budget=BUDGET, message_id="homeops-hygiene")

    # Unreachable / slow / empty: stay silent (weekly cadence tolerates a skip,
    # same convention as crusher_review.py / arnold_queue_check.py). a2a_client
    # never raises, so this degrades to exit 0, never a KubeJobFailed page.
    if not text:
        log("no agent text (state=%s) -- silent skipped run; next week retries" % state)
        log("HYGIENE_RESULT=skipped agent=%s state=%s" % (AGENT_NAME, state))
        return 0

    log("agent reply (state=%s) %s" % (state, a2a_client.fingerprint(text)))

    t = text.strip()

    # ALL CLEAR -> silent; checked before the FYI: gate (same precedence as the
    # original inline script). Line-leading only, so a finding that merely
    # mentions "all clear" can't suppress the digest.
    if _ALL_CLEAR_RE.search(t):
        log("ALL CLEAR -- nothing sent")
        log("HYGIENE_RESULT=allclear agent=%s" % AGENT_NAME)
        return 0

    # Positive gate (inbox-spam fix): only a well-formed FYI: digest may reach
    # the mail sink, and only the findings after the tag -- never the
    # narration above it. Anything else -- untagged local-model garbage, a
    # wrong-language reply, a tool-init error string ("failed to extract
    # tools" / "session not found"), a tag with nothing after it -- is
    # malformed; log and exit clean so a bad run can NEVER notify Rob.
    digest = extract_digest(t)
    if not digest:
        log("no FYI: digest -- malformed agent output, not notifying")
        log("HYGIENE_RESULT=malformed agent=%s" % AGENT_NAME)
        return 0
    log("digest %s (dropped %d chars of pre-tag/narration text)"
        % (a2a_client.fingerprint(digest), len(t) - len(digest)))

    # Backstop for the prompt's "no non-findings" rule: drop bullets the agent
    # itself says need no change. If that empties the digest, it was all clear.
    digest, dropped, kept = drop_no_action(digest)
    if dropped:
        log("dropped %d no-action item(s), %d kept" % (dropped, kept))
        if not kept:
            log("only no-action items -- nothing sent")
            log("HYGIENE_RESULT=allclear agent=%s" % AGENT_NAME)
            return 0

    # English-only send-gate (shared english_gate; home-ops#15899). A mixed-language reply
    # can carry a valid FYI: tag yet a CJK body; that must never reach the mail sink. Treat
    # as malformed -- log a fingerprint and exit clean so the daily cadence retries.
    if is_non_english(digest):
        log("non-English reply (CJK detected) -- English-only contract violated, not notifying")
        log("HYGIENE_RESULT=non-english agent=%s" % AGENT_NAME)
        return 0

    msg = cap(digest)
    try:
        code = notify_email("%s -- %s" % (TITLE, day), msg)
        log("themed FYI digest emailed (HTTP %s)" % code)
        log("HYGIENE_RESULT=sent agent=%s" % AGENT_NAME)
    except Exception as e:  # noqa: BLE001
        log("WARN: notify-mcp delivery failed: %s" % type(e).__name__)
        log("HYGIENE_RESULT=delivery-failed agent=%s" % AGENT_NAME)
    return 0


if __name__ == "__main__":
    sys.exit(main())
