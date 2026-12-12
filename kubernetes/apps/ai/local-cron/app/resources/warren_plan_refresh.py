#!/usr/bin/env python3
"""warren monthly retirement-plan refresh (local-cron, kagent tier).

Invokes the in-cluster `warren` financial-advisor kagent agent over the shared,
tested a2a_client (kagent-controller.ai:8083/mcp, invoke_agent) and asks it to
re-pull the live portfolio + finance model and RE-SOLVE the retirement plan with
Owl, PERSISTING the refreshed plan into the finance memory namespace itself.

Replaces the inline `curl | jq` raw-A2A glue that called the dead kagent-1.0
per-agent endpoint (`http://warren.ai:8080/`), removed when kagent's ATE
rewrite retired per-agent Services -- see a2a_client's module docstring. Moving
onto a2a_client also drops a FIXED `messageId` ("warren-plan-refresh") that
pinned an eternal stale Session; a2a_client appends a per-run nonce instead.

Data classification (unchanged from the prior script, strictly preserved):
everything warren touches is RESTRICTED. All figures (balances, spend,
lifetime totals, conversion amounts) are written by the agent ITSELF into
memory-mcp (finance namespace) -- the designated in-cluster Restricted store.
This runner sends NO Pushover and NO email, and ECHOES ONLY a small fixed
status vocabulary to the log (never warren's raw reply text) because this
job's stdout ships to Loki (indexed) -- belt-and-suspenders against a figure
leaking into Loki even if warren itself breaks its own figure-free contract.

Persist-first: warren's system prompt writes the result entity + inputs FIRST,
then solves, then appends outputs -- so even a timeout or transport failure
here may still have a saved plan; check the finance memory namespace before
assuming data loss from this job's exit code. A non-"REFRESHED ok" exit is the
correct, VISIBLE last-run signal (KubeJobFailed) -- this job deliberately does
NOT degrade failures to a silent skip the way the digest-style crons do.

Entity naming + success evidence (2026-12-08): the RUNNER owns the entity name
(`Owl Retirement Plan Solve YYYY-MM-01`: the first of the run month in
America/New_York, matching the existing monthly entities) and passes it
to the agent as the exact name to use. The agent used to invent the name and
hallucinated the date, so every run/retry created a NEW entity; now a retry in
the same month targets the same entity. A "REFRESHED ok" reply alone is no longer
success: the runner reads the entity back (memory-mcp) and requires at least one
NEW `OWL_SOLVE_OUTPUT` observation since before the call and no new
`OWL_SOLVE_FAILED` one (an Owl validation failure returned "ok" in ~3s on
2026-12-05). Only observation COUNTS are logged, never contents.

Input freshness + rate pinning (2026-12-12): a new output observation alone is
not enough -- a run once re-seeded from the previous plan's balances and Owl
silently fell back to its `conservative` rate method when the rate settings were
dropped. The agent must also add this run's `OWL_SOLVE_INPUTS` (balances source +
as_of date) and `OWL_SOLVE_SETTINGS` (rate method + assumed defaults)
observations; the runner fails `stale-inputs` / `wrong-rates` unless they are
new, fresh, and correct. Only dates, names and result tags are ever logged.

Env: AGENT_URL AGENT AGENT_NAME PROMPT [BUDGET_SECONDS=1500]
     [EXPECT_RATE_METHOD=historical_average] [MAX_INPUT_AGE_DAYS=3]
"""
import datetime
import os
import re
import sys
from zoneinfo import ZoneInfo

import a2a_client
import memory_mcp_client

AGENT_URL = os.environ["AGENT_URL"]
# The real kagent Agent CR name (namespace `ai`) to invoke via AGENT_URL's MCP
# endpoint -- distinct from AGENT_NAME (log label only).
AGENT = os.environ["AGENT"]
AGENT_NAME = os.environ.get("AGENT_NAME", "warren")
# Per attempt; the job's activeDeadlineSeconds (3300) covers two attempts, so
# this client-side timeout fires first on each, matching the old curl
# --max-time 1500 ceiling.
BUDGET = int(os.environ.get("BUDGET_SECONDS", "1500"))
EXPECT_RATE_METHOD = os.environ.get("EXPECT_RATE_METHOD", "historical_average")
MAX_INPUT_AGE_DAYS = int(os.environ.get("MAX_INPUT_AGE_DAYS", "3"))
# Owl defaults that must never be silently assumed: a name in assumed_defaults
# means the agent omitted the argument.
FORBIDDEN_DEFAULTS = ("rate_method", "initial_allocation", "state")


OUTPUT_MARK = "OWL_SOLVE_OUTPUT"
FAILED_MARK = "OWL_SOLVE_FAILED"
INPUTS_MARK = "OWL_SOLVE_INPUTS"
SETTINGS_MARK = "OWL_SOLVE_SETTINGS"


def log(m):
    print(m, flush=True)


def entity_name(now=None):
    """Runner-owned entity name: one per month, so a same-month retry updates it."""
    now = now or datetime.datetime.now(ZoneInfo("America/New_York"))
    return "Owl Retirement Plan Solve %s-01" % now.strftime("%Y-%m")


def build_prompt(base, name):
    return ("%s\n\nRUN PARAMETERS (set by the runner, do not change): the plan result "
            "entity is named EXACTLY \"%s\" in the finance memory namespace. Use that "
            "exact name; never invent or alter an entity name or date. If it already "
            "exists (an earlier attempt this month), add observations to it instead of "
            "creating another entity. Prefix each observation holding solved outputs "
            "with \"%s:\". If Owl errors or fails validation, add one observation "
            "starting \"%s:\" (no figures) and reply ERROR:. Also add exactly one "
            "observation starting \"%s:\" (balances_source and as_of date, "
            "format as_of=YYYY-MM-DD) and exactly one starting \"%s:\" (rate_method, "
            "frm, to, assumed_defaults); the run is not complete without both."
            % (base, name, OUTPUT_MARK, FAILED_MARK, INPUTS_MARK, SETTINGS_MARK))


def mark_counts(obs):
    obs = obs or []
    return (sum(1 for o in obs if str(o).lstrip().startswith(OUTPUT_MARK)),
            sum(1 for o in obs if str(o).lstrip().startswith(FAILED_MARK)))


def new_marked(before, after, mark):
    """Observations carrying `mark` that were appended since `before` (the
    entity may already hold an earlier attempt's). Latest first-wins is not
    assumed: we return the newest one, or None."""
    b = [o for o in (before or []) if str(o).lstrip().startswith(mark)]
    a = [str(o).lstrip() for o in (after or []) if str(o).lstrip().startswith(mark)]
    fresh = a[len(b):]
    return fresh[-1] if fresh else None


def check_inputs(obs, today):
    """True iff the INPUTS observation carries a parseable as_of that is not
    older than MAX_INPUT_AGE_DAYS."""
    if obs is None:
        return False
    m = re.search(r"\bas_of=(\d{4}-\d{2}-\d{2})\b", obs)
    if not m:
        return False
    try:
        as_of = datetime.date.fromisoformat(m.group(1))
    except ValueError:
        return False
    return (today - as_of).days <= MAX_INPUT_AGE_DAYS


def check_settings(obs):
    """True iff the SETTINGS observation pins the expected rate method and none
    of the forbidden Owl defaults were assumed."""
    if obs is None:
        return False
    m = re.search(r"\brate_method=([\w-]+)", obs)
    if not m or m.group(1) != EXPECT_RATE_METHOD:
        return False
    d = re.search(r"\bassumed_defaults=(.*)$", obs)
    names = set(re.split(r"[\s,;]+", d.group(1).strip().lower())) if d else set()
    return not names.intersection(FORBIDDEN_DEFAULTS)


def main():
    name = entity_name()
    prompt = build_prompt(os.environ["PROMPT"].strip(), name)

    before = memory_mcp_client.get_observations(name)
    if before is None:
        log("warren-plan-refresh: cannot read finance memory before the call -- "
            "not invoking")
        log("WARREN_REFRESH_RESULT=memory-unreadable agent=%s" % AGENT_NAME)
        return 1
    out_before, fail_before = mark_counts(before)

    # Write a line BEFORE the long blocking call. Vector's kubernetes_logs source
    # ignores a log file "too small to fingerprint" (empty) and only re-globs every
    # 60s, so a pod whose ONLY output lands at the end and is deleted soon after
    # ships nothing to Loki (the 2026-12-01 run: result line written 31s before
    # the pod was deleted -- zero lines in Loki). Fixed vocabulary, no figures.
    log("warren-plan-refresh: invoking agent=%s budget=%ds" % (AGENT, BUDGET))

    text, state = a2a_client.call_agent(
        AGENT_URL, AGENT, prompt, budget=BUDGET, message_id="warren-plan-refresh")

    t = (text or "").strip()

    # Reply MUST be figure-free by contract; guard anyway. Only a small
    # allowlisted status vocabulary is ever echoed to the log, so a
    # misbehaving reply can never leak a balance/figure into Loki.
    if "REFRESHED ok" in t:
        # The token is a claim, not evidence: confirm the solve's outputs landed.
        after = memory_mcp_client.get_observations(name)
        if after is None:
            log("warren-plan-refresh: REFRESHED ok claimed but memory unreadable "
                "(state=%s) -- unverified" % state)
            log("WARREN_REFRESH_RESULT=unverified agent=%s" % AGENT_NAME)
            return 1
        out_after, fail_after = mark_counts(after)
        if fail_after > fail_before:
            log("warren-plan-refresh: REFRESHED ok claimed but agent recorded a "
                "solve failure (state=%s, reply %s)" % (state, a2a_client.fingerprint(t)))
            log("WARREN_REFRESH_RESULT=solve-failed agent=%s" % AGENT_NAME)
            return 1
        if out_after <= out_before:
            log("warren-plan-refresh: REFRESHED ok claimed but no new solve outputs "
                "in memory (state=%s, reply %s)" % (state, a2a_client.fingerprint(t)))
            log("WARREN_REFRESH_RESULT=no-outputs agent=%s" % AGENT_NAME)
            return 1
        today = datetime.datetime.now(ZoneInfo("America/New_York")).date()
        if not check_inputs(new_marked(before, after, INPUTS_MARK), today):
            log("warren-plan-refresh: REFRESHED ok claimed but this run recorded no "
                "fresh solve inputs (state=%s, max_age_days=%d)" % (state, MAX_INPUT_AGE_DAYS))
            log("WARREN_REFRESH_RESULT=stale-inputs agent=%s" % AGENT_NAME)
            return 1
        if not check_settings(new_marked(before, after, SETTINGS_MARK)):
            log("warren-plan-refresh: REFRESHED ok claimed but rate settings missing, "
                "not %s, or a pinned default was assumed (state=%s)"
                % (EXPECT_RATE_METHOD, state))
            log("WARREN_REFRESH_RESULT=wrong-rates agent=%s" % AGENT_NAME)
            return 1
        log("warren-plan-refresh: REFRESHED ok verified (state=%s, new_output_obs=%d)"
            % (state, out_after - out_before))
        log("WARREN_REFRESH_RESULT=ok agent=%s" % AGENT_NAME)
        return 0

    if "ERROR:" in t:
        # Echo only the fixed prefix, not warren's free text, to keep any
        # stray figures out of the log.
        log("warren-plan-refresh: warren reported ERROR (state=%s) -- check "
            "the finance memory namespace" % state)
        log("WARREN_REFRESH_RESULT=error agent=%s" % AGENT_NAME)
        return 1

    if not t:
        log("warren-plan-refresh: empty reply (state=%s) -- likely persisted "
            "via persist-first; check memory" % state)
        log("WARREN_REFRESH_RESULT=empty agent=%s" % AGENT_NAME)
        return 1

    log("warren-plan-refresh: unexpected non-token reply (state=%s) -- not "
        "echoed (may contain figures); check memory" % state)
    log("WARREN_REFRESH_RESULT=unexpected agent=%s" % AGENT_NAME)
    return 1


if __name__ == "__main__":
    sys.exit(main())
