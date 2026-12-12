#!/usr/bin/env python3
"""Shared agent-invocation client for the local-cron triage + doer jobs.

ONE tested contract for talking to a kagent operator, so triage crons and the
doer pipeline carry a single client instead of duplicating this logic.

kagent 1.0's ATE rewrite (~2026-11-10) removed the per-agent Deployment +
Service + raw-A2A-JSON-RPC model this client used to speak (`http://<agent>
.ai:8080/`, `message/send` / `tasks/get`). Agents now run as transient
gVisor-sandboxed Actors on a shared WorkerPool, and the only HTTP surface the
controller exposes for invoking one is its own built-in MCP server at
`kagent-controller.ai:8083/mcp` (Streamable HTTP; kagent-dev/kagent#1160 —
the same endpoint Claude Code uses via kagent-mcp.${SECRET_DOMAIN}/mcp). So
this client now speaks MCP (`tools/call` -> `invoke_agent`), not A2A directly
— kagent's own MCP server is itself the A2A front door.

Contract:
  1. POST `tools/call` / `invoke_agent` with the target agent + prompt.
  2. The controller blocks until the agent's task reaches a terminal state
     (observed empirically: no partial/non-terminal response, no separate
     poll step needed) and returns the result inline.

`call_agent` NEVER raises for an operational failure (transport error,
timeout, task failure). It returns `("", "<state>")` and lets the caller
decide whether that is a silent no-op (triage) or a logged skip (doer). This
is what turns a slow/misbehaving agent into a silent skipped run instead of a
KubeJobFailed page. Stdlib only — runs on the doer's python image and the
triage python image with nothing to pip-install.

Every prompt is prefixed with today's date (`date_preamble`), computed at call
time. The local models have no clock: told to "compute the age from today", the
infra watcher guessed today from its training data and reported the same
12/02/2026 UPS self-test as "94d old", "7+ months ago" and finally "future --
likely clock skew on the NMCs" (2026-12-05..07). Putting the date in the prompt
here covers every caller at once.
"""
import datetime
import hashlib
import json
import urllib.request
import uuid

try:
    from zoneinfo import ZoneInfo
    _ET = ZoneInfo("America/New_York")
except Exception:  # noqa: BLE001 -- no tzdb in the image: use the pod's local zone
    _ET = None

# Terminal MCP/A2A task states (after stripping any `task_state_` / `TASK_STATE_`
# prefix and lowercasing). `working`/`submitted`/`auth-required` would be the
# non-terminal ones, but kagent's invoke_agent tool call blocks until terminal,
# so in practice we only ever see one of these.
TERMINAL = {"completed", "failed", "canceled", "rejected", "unknown", "input-required"}


def _parse_jsonrpc(raw):
    """Body may be a plain JSON-RPC object OR an SSE stream of `data: {…}` lines
    (kagent's MCP endpoint advertises `text/event-stream`). Return the last JSON
    object."""
    raw = raw.strip()
    if raw.startswith("{"):
        try:
            return json.loads(raw)
        except Exception:
            return {}
    obj = {}
    for line in raw.splitlines():
        line = line.strip()
        if line.startswith("data:"):
            chunk = line[5:].strip()
            if chunk and chunk != "[DONE]":
                try:
                    obj = json.loads(chunk)
                except Exception:
                    pass
    return obj


def _post(url, payload, timeout):
    body = json.dumps(payload).encode()
    req = urllib.request.Request(url, data=body, headers={
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    })
    raw = urllib.request.urlopen(req, timeout=timeout).read().decode()
    return _parse_jsonrpc(raw)


def _task_dump_text(s):
    """kagent falls back to serializing the WHOLE A2A task into the content part when
    the agent ends without a final text answer (e.g. the strong tier failed over to the
    7B model mid-run and it stopped on a tool call). Passing that verbatim downstream emailed Rob a
    wall of function_call/function_response JSON (2026-11-21 SparkVllmDriverPodDown).
    If `s` is such a dump, return only the agent's prose text parts (status message
    first, else the last artifact carrying text); '' when there is none. Anything
    that is not an A2A task dump is returned unchanged."""
    st = (s or "").strip()
    if not st.startswith("{"):
        return s or ""
    try:
        task = json.loads(st)
    except ValueError:
        return s
    # Only an A2A Task shape counts as a dump; any other JSON object is a legitimate
    # reply (the doer accepts a bare {...} intent proposal) and passes through.
    if not isinstance(task, dict) or not ({"artifacts", "history"} & set(task)
                                          or task.get("kind") == "task"):
        return s

    def texts(parts):
        out = []
        for p in parts or []:
            if not isinstance(p, dict):
                continue
            ptype = ((p.get("metadata") or {}).get("kagent.dev/a2a/part-type") or "")
            if ptype.startswith("function_") or "data" in p:
                continue
            t = p.get("text")
            if isinstance(t, str) and t.strip():
                out.append(t.strip())
        return out

    msg = (task.get("status") or {}).get("message") or {}
    found = texts(msg.get("parts"))
    if not found:
        for art in reversed(task.get("artifacts") or []):
            found = texts((art or {}).get("parts"))
            if found:
                break
    return "\n\n".join(found)


def _extract_text(tool_result):
    """kagent's invoke_agent MCP tool returns {"content":[{"type":"text",
    "text":...}], "structuredContent":{...,"text":...}, "isError":bool}. Prefer
    structuredContent.text (the clean final string); fall back to the content
    parts kagent always also populates."""
    sc = tool_result.get("structuredContent") or {}
    if sc.get("text"):
        return _task_dump_text(sc["text"])
    parts = [p.get("text", "") for p in (tool_result.get("content") or [])
             if p.get("type") == "text"]
    return _task_dump_text(parts[-1]) if parts else ""


def _state_of(tool_result):
    sc = tool_result.get("structuredContent") or {}
    state = sc.get("state") or ""
    # kagent reports "TASK_STATE_FAILED" / "TASK_STATE_COMPLETED" etc.
    if state.lower().startswith("task_state_"):
        state = state[len("task_state_"):]
    state = state.lower()
    if state:
        return state
    return "failed" if tool_result.get("isError") else "?"


def date_preamble(now=None):
    """The line prepended to every agent prompt. `now` is the test seam."""
    if now is None:
        now = datetime.datetime.now(_ET) if _ET else datetime.datetime.now().astimezone()
    zone = "America/New_York" if _ET else (now.tzname() or "local time")
    return ("CURRENT DATE: today is %s %s (%s). Use this date, not one you remember, "
            "for every age, overdue, expiry or past/future judgment: a date on or "
            "before today is in the past.\n\n"
            % (now.strftime("%A"), now.strftime("%Y-%m-%d"), zone))


def call_agent(agent_mcp_url, agent_name, prompt, budget=600, poll_interval=10,
                message_id="local-cron", agent_namespace="ai"):
    """Send `prompt` to the kagent Agent `agent_name` (namespace `agent_namespace`)
    via the kagent controller's MCP endpoint at `agent_mcp_url`. Return
    (final_text, state) within `budget` s.

    Returns ("", state) on any operational failure — never raises for one.
    `poll_interval` is kept in the signature for call-site compatibility but is
    unused: invoke_agent blocks until the task is terminal, there is nothing to
    poll.
    """
    text, state, _ = call_agent_detail(agent_mcp_url, agent_name, prompt,
                                       budget=budget, message_id=message_id,
                                       agent_namespace=agent_namespace)
    return text, state


def call_agent_detail(agent_mcp_url, agent_name, prompt, budget=600,
                      message_id="local-cron", agent_namespace="ai"):
    """`call_agent`, plus the ids of the turn that produced the reply:
    (final_text, state, {"session_id": ..., "task_id": ...}). The ids dict is
    empty on a transport/JSON-RPC failure or when kagent omits them."""
    # The A2A `message_id` is a STICKY SESSION KEY: invoke_agent maps a given
    # message_id to the FIRST Session created with it and reuses that Session on
    # every later call — and a Session freezes its resolved tool wiring (e.g. a
    # RemoteMCPServer's URL) at creation time. So a caller passing a fixed
    # message_id ("crusher-weight-sync", "crusher-review", "doer", …) pins every
    # run to one eternal Session whose config can no longer track reality: when
    # the mcp-gateway RMS url moved to /mcp/stateful (home-ops#15929), the
    # pre-existing crusher-weight-sync Session kept POSTing the stale /mcp and
    # every nightly run failed `context deadline exceeded` (Vikunja #96) —
    # resnapshotting the Agent and draining the WorkerPool did NOT help because
    # the frozen state lived in the Session, not the Agent template or the pod.
    # Appending a per-invocation nonce makes every run a FRESH Session that
    # resolves the CURRENT config, which is the correct semantics for these
    # stateless, independent cron runs (they carry no cross-run conversation).
    # The caller's string stays as a human-readable prefix. (Trade-off: a new
    # Session per run; the kagent controller's sessions.idleTtl (48h,
    # home-ops #16135) expires them, so they don't accumulate.)
    run_message_id = "%s-%s" % (message_id, uuid.uuid4().hex)
    call = {
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {
            "name": "invoke_agent",
            "arguments": {
                "agent": {"namespace": agent_namespace, "name": agent_name},
                "message": date_preamble() + prompt,
                "message_id": run_message_id,
            },
        },
    }
    try:
        d = _post(agent_mcp_url, call, timeout=max(30, budget))
    except Exception as e:
        return "", "transport-error: %r" % e, {}

    if d.get("error"):
        # JSON-RPC-level failure (bad agent name/namespace, malformed call) —
        # never a backend/model issue, but still a non-productive terminal.
        return "", "transport-error: %r" % d["error"], {}

    result = d.get("result") or {}
    text = _extract_text(result)
    state = _state_of(result)
    sc = result.get("structuredContent") or {}
    ids = {k: sc[k] for k in ("session_id", "task_id") if sc.get(k)}
    return text, state, ids


def turn_tool_calls(agent_mcp_url, session_id, task_id, timeout=30):
    """How many tool calls the agent made in the turn `task_id` of Session
    `session_id`, read back with the controller's `get_session` tool. None when
    that can't be established: missing ids, any transport/parse failure, the
    turn not among those returned, or kagent clipping it. A clipped turn drops
    its `tool_calls` list, so it must never read as zero — at 4 KiB the 9-call
    network-triage turn of 2026-11-30 came back with none."""
    if not (session_id and task_id):
        return None
    call = {
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {
            "name": "get_session",
            # Turns carry the prompt, reply and tool-call NAMES only (no tool
            # output), ~11 KiB for a triage turn; 256 KiB leaves wide margin.
            "arguments": {"session_id": session_id, "last_turns": 3,
                          "max_bytes": 262144},
        },
    }
    try:
        d = _post(agent_mcp_url, call, timeout=timeout)
        sc = (d.get("result") or {}).get("structuredContent") or {}
        for turn in sc.get("turns") or []:
            if turn.get("task_id") == task_id:
                if turn.get("clipped"):
                    return None
                return len(turn.get("tool_calls") or [])
    except Exception:  # noqa: BLE001 -- unknown, never zero
        return None
    return None


# Substrings that mean the agent's MODEL BACKEND was unreachable — the GPU-backed
# serving (Ollama on the P40, vLLM on the Spark) behind LiteLLM, or LiteLLM itself
# mid-roll — OR the agent's sandboxed Actor couldn't reach it/its MCP tools at the
# network layer (kagent 1.0 ATE EgressPolicy gap; see
# reference_kagent_ate_egresspolicy_blocks_all_agent_invocation in memory).
# Distinct from the model replying with garbage. Only consulted on a
# non-productive terminal state, so a healthy reply that happens to mention one of
# these words can't trip it (its state is `completed`, not `failed`).
_BACKEND_MARKERS = (
    "no deployments available", "connection refused", "stream_error",
    "apiconnectionerror", "service unavailable", "upstream connect error",
    "econnrefused", "litellm", ":4000", "403", "forbidden",
)


# The agent's conversation (prompt + accumulated tool output) outgrew the model's
# context window: vLLM's "maximum context length", or LiteLLM's
# ContextWindowExceededError -- which, since the strong-fallback input cap was
# enforced (home-ops#16667), is also what the 7B fallback now returns instead of
# truncating to garbage. The backend is UP; re-asking the same sweep reproduces the
# overflow, so this must NOT be treated as the retryable GPU-outage case even though
# the error text names litellm. Seen live on storage-triage 2026-11-29..12-04
# (cluster-wide pod + Longhorn backup listings pushed it past 131072 tokens).
_OVERFLOW_MARKERS = (
    "contextwindowexceeded", "maximum context length", "context window exceeded",
)


def is_context_overflow(text, state):
    """True when a run ended `failed` because the model's context window was
    exceeded. Only a `failed` state counts, so a completed reply that merely
    mentions context windows can't trip it."""
    if state != "failed":
        return False
    low = (text or "").lower()
    return any(m in low for m in _OVERFLOW_MARKERS)


# kagent does not pass the LiteLLM/vLLM overflow text through: since 2026-12 an
# over-window run fails with only "OpenAI API error: 400 Bad Request". Of the
# failed operator-cron tasks 2026-12-10..12, every bare 400 was a single
# unscoped tool response (0.4-3.9 MB) pushing the conversation past 131072
# tokens. Separate from is_context_overflow because the caller re-asks once on
# this weaker signal (a fresh Session usually picks narrower calls), whereas
# the explicit markers are definitive.
_BARE_400_MARKERS = ("400 bad request",)


def is_probable_overflow(text, state):
    """True when a run ended `failed` with only a bare HTTP 400 from the model
    call, which on this fleet means a context-window overflow."""
    if state != "failed":
        return False
    low = (text or "").lower()
    return any(m in low for m in _BARE_400_MARKERS)


def is_backend_unavailable(text, state):
    """True when a run failed because the model backend (GPU) — or the sandbox's
    egress to it — was unreachable: the retryable 'missing GPU/egress, requeue and
    retry when available' case. Shared by the triage and doer crons so both
    requeue on the same signal."""
    # Transport failure reaching the controller/MCP endpoint itself.
    if state.startswith("transport-error"):
        return True
    # A context-window overflow names litellm but the backend is serving; it is
    # not retryable by waiting (see is_context_overflow).
    if is_context_overflow(text, state):
        return False
    # Agent reached but the task terminated 'failed': backend-down only if it
    # returned no text to classify, or its text names an upstream model/transport
    # error. A 'failed' task with a real (but untagged) reply is model drift, not a
    # GPU/egress outage — that stays `malformed` for the caller to classify.
    if state == "failed":
        low = (text or "").lower()
        if not low.strip():
            return True
        if any(m in low for m in _BACKEND_MARKERS):
            return True
    return False


def fingerprint(text):
    """Log-safe stand-in for an agent reply: length plus a short SHA-256 prefix.

    Runner stdout is shipped to Loki (30-day retention). Agent replies from
    Restricted-tier personas (health, finance, personal planning) must never
    reach it, so runners log this instead of the text. The hash lets two runs
    be correlated ("same reply twice") without exposing a word of the content.
    """
    t = text or ""
    return "len=%d sha256=%s" % (len(t), hashlib.sha256(t.encode("utf-8", "replace")).hexdigest()[:8])
