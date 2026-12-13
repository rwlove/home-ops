"""Tests for triage_run's grounding gate and per-item roster strip, and for
a2a_client.turn_tool_calls -- run: python3 -m unittest test_triage_run

The regression body is the 2026-11-30 12:45 ET network-triage email: a corrective
re-ask in a fresh Session answered with zero tool calls, and four of its seven
bullets were healthy-status roster lines.
"""
import os
import unittest
from unittest import mock

# triage_run reads its required env at import time.
for _k in ("AGENT_URL", "AGENT", "AGENT_NAME", "TITLE", "PROMPT"):
    os.environ.setdefault(_k, "test")

import a2a_client  # noqa: E402
import triage_run  # noqa: E402

EMAIL_1130 = """

PROBLEM:
- Cilium BGP: 4 peers listed but all 4 show `MissingAuthSecret` condition status `True` — no authentication configured on any peer. While this is likely intentional on a trusted LAN, the CRs report a firing condition. Propose: human to confirm auth posture; if intentional, add a comment to the BGP config to suppress the alert.
- CiliumNetworkPolicy: 147 policy-drop events in last hour, all ICMP from pods in `kube-system` (coredns, cilium-health checks) and `default` namespace — pattern matches expected restart/reconcile noise, not a sustained block. No action needed.
- cert-manager: No Certificate objects in renewal window or past expiry. All clear.
- DNS: coredns pods healthy, 0 DNS failures in last hour. All clear.
- Gateway/LB: gateway endpoints healthy, no LB failures. All clear.
- Omada: listDevices returned 0 devices — controller may be unavailable or misconfigured. Propose: human to check Omada controller connectivity and OMADA_SITE_ID env var. This is a human-only investigation.
- NetBox: no response available. Propose: human to verify NetBox MCP endpoint reachability."""


class StripBenignItems(unittest.TestCase):
    def test_1130_roster_items_dropped(self):
        out = triage_run.strip_benign_items(
            triage_run.strip_roster(triage_run.strip_preamble(EMAIL_1130)))
        for gone in ("CiliumNetworkPolicy", "cert-manager", "DNS:", "Gateway/LB"):
            self.assertNotIn(gone, out)
        for kept in ("Cilium BGP", "Omada", "NetBox"):
            self.assertIn(kept, out)
        self.assertTrue(out.startswith("PROBLEM:"))

    def test_only_roster_left_is_empty_finding(self):
        body = ("PROBLEM:\n- cert-manager: nothing expiring. All clear.\n"
                "- DNS: healthy. **No action required.**")
        out = triage_run.strip_benign_items(body)
        self.assertTrue(triage_run.is_empty_finding(out))

    def test_item_that_proposes_is_kept(self):
        body = ("PROBLEM:\n- worker3 BGP session down 2h. Propose: check the "
                "uplink. All clear on the other 10 nodes. No action needed.")
        self.assertEqual(triage_run.strip_benign_items(body), body)

    def test_verdict_not_at_end_is_kept(self):
        body = "PROBLEM:\n- DNS: no action needed earlier, now 40% SERVFAIL."
        self.assertEqual(triage_run.strip_benign_items(body), body)

    def test_bold_lead_item(self):
        body = ("PROBLEM:\n**Ceph** OSD 4 down 3h. Propose: check the disk.\n"
                "**Longhorn** all volumes healthy. All clear.")
        out = triage_run.strip_benign_items(body)
        self.assertIn("Ceph", out)
        self.assertNotIn("Longhorn", out)

    def test_tag_line_and_prose_untouched(self):
        body = "PROBLEM: the gateway WAN is down. All clear elsewhere."
        self.assertEqual(triage_run.strip_benign_items(body), body)

    def test_bold_tag_line_never_dropped(self):
        body = "**PROBLEM:** worker4 cordoned for 4 days, maintenance over. All clear."
        self.assertEqual(triage_run.strip_benign_items(body), body)

    def test_heading_does_not_keep_roster_item_alive(self):
        body = ("PROBLEM:\n- cert-manager: nothing expiring. All clear.\n"
                "## Storage\n**Ceph** OSD 4 down 3h. Propose: check the disk.")
        out = triage_run.strip_benign_items(body)
        self.assertNotIn("cert-manager", out)
        self.assertIn("## Storage", out)
        self.assertIn("Ceph", out)

    def test_recheck_header_stays_with_its_items(self):
        body = ("PROBLEM:\n- DNS: healthy. No action needed.\n"
                "Recurring (flagged as transient 3+ times in 7 days):\n"
                "- [pod] ollama-0 CrashLoopBackOff, 14 restarts")
        out = triage_run.strip_benign_items(body)
        self.assertNotIn("DNS", out)
        self.assertIn("Recurring (flagged", out)
        self.assertIn("ollama-0", out)

    def test_unindented_verdict_line_does_not_drop_real_item(self):
        body = "PROBLEM:\n- Ceph OSD 4 down 3h.\nAll clear."
        out = triage_run.strip_benign_items(body)
        self.assertIn("Ceph OSD 4 down", out)

    def test_continuation_line_belongs_to_item(self):
        body = ("PROBLEM:\n- cert-manager: one cert renews tomorrow,\n"
                "  renewal already scheduled. All clear.\n"
                "- Omada: AP offline. Propose: power-cycle it.")
        out = triage_run.strip_benign_items(body)
        self.assertNotIn("renewal already scheduled", out)
        self.assertIn("Omada", out)


# Reconstructed leak / finding bodies for the shared is_empty_finding gate.
# 2026-11-13 storage-triage: healthy narrative PREAMBLE under a PROBLEM tag (the
# real finding had been dropped as confirmed-protected). Reconstructed from the
# docstring of is_empty_finding -- the original body was not preserved.
LEAK_1113 = (
    "PROBLEM: All Longhorn volumes show `lastBackupAt` within their recurring-job "
    "windows and the replicas are healthy. The detached volumes are owned by "
    "CronJobs and scaled-to-zero workloads, so these are expected lifecycle "
    "patterns rather than gaps."
)
# 2026-11-14 observability-triage: a REAL itemized reply, every item shaped
# "**Name** (details) - text." (bold-lead, no dash). Must stay KEPT.
REAL_1114 = (
    "PROBLEM:\n"
    "**KagentFleetTaskActivityStale** (critical) - no fleet task activity for 6h. "
    "Propose checking the controller logs.\n"
    "**KubeletTooManyPods** (warning) - a node is at its pod limit. Propose "
    "draining one workload."
)
# 2026-12-05 infra-triage-manual-0817 (addresses and device names removed): ONE
# un-bulleted paragraph that is a real, wrong-or-right finding with a proposal.
PARA_0817 = (
    "PROBLEM: SNMP exporter targets for the UPS units and the storage host's BMC "
    "are `up=1` but zero device-specific metrics are scraped -- no UPS "
    "battery/load/runtime or BMC power-supply/fan/temperature metrics in "
    "Prometheus despite all 9 SNMP targets being reachable. Root cause: exporter "
    "`snmp.yaml` profile mismatch, wrong community string, or OID walk returning "
    "empty. Next step: exec into the exporter pod and snmpwalk the device, then "
    "fix the job's `snmp.yaml` mapping."
)


class IsEmptyFinding(unittest.TestCase):
    def test_1113_healthy_narrative_stays_dropped(self):
        self.assertTrue(triage_run.is_empty_finding(LEAK_1113))

    def test_1114_bold_lead_items_stay_kept(self):
        self.assertFalse(triage_run.is_empty_finding(REAL_1114))

    def test_0817_single_paragraph_finding_now_kept(self):
        self.assertFalse(triage_run.is_empty_finding(PARA_0817))

    def test_bare_tag_and_roster_only_dropped(self):
        self.assertTrue(triage_run.is_empty_finding("PROBLEM:"))
        self.assertTrue(triage_run.is_empty_finding("PROBLEM:\n\n   "))
        self.assertTrue(triage_run.is_empty_finding("PROBLEM: - ok."))

    def test_narrative_that_negates_its_own_proposal_dropped(self):
        for t in (
            "PROBLEM: Every pod is Running and every backup completed on schedule; "
            "no action needed and nothing to fix.",
            "PROBLEM: The earlier errors cleared on their own and the cluster is "
            "healthy. No next step is required.",
            "PROBLEM: All nodes are healthy and there were no failures this run. "
            "All clear.",
        ):
            self.assertTrue(triage_run.is_empty_finding(t), t)

    def test_proposal_without_a_failure_dropped(self):
        t = ("PROBLEM: All volumes are protected on schedule and replicas are "
             "healthy. Proposed fix: keep monitoring the recurring jobs.")
        self.assertTrue(triage_run.is_empty_finding(t))

    def test_failure_without_a_proposal_dropped(self):
        t = ("PROBLEM: Two pods crashed earlier in the window and were restarted "
             "by their controllers; the node was briefly unavailable.")
        self.assertTrue(triage_run.is_empty_finding(t))

    def test_narration_never_counts_as_a_finding(self):
        t = triage_run.strip_preamble(
            "Let me check the exporter.\nPROBLEM:\nLet me look at the metrics.")
        self.assertTrue(triage_run.is_empty_finding(t))

    def test_prose_finding_with_second_tag_or_bullet_unchanged(self):
        self.assertFalse(triage_run.is_empty_finding(
            "PROBLEM: - a node is NotReady. Propose a reboot window."))

    def test_prose_finding_survives_the_full_strip_chain(self):
        body = triage_run.strip_benign_items(
            triage_run.strip_roster(triage_run.strip_preamble(PARA_0817)))
        self.assertFalse(triage_run.is_empty_finding(body))


class Grounding(unittest.TestCase):
    TURN = {"session_id": "s", "task_id": "t"}

    def test_zero_calls_is_ungrounded(self):
        self.assertTrue(triage_run.is_ungrounded(self.TURN, lambda *a: 0))

    def test_calls_made_is_grounded(self):
        self.assertFalse(triage_run.is_ungrounded(self.TURN, lambda *a: 9))

    def test_unknown_fails_open(self):
        self.assertFalse(triage_run.is_ungrounded(self.TURN, lambda *a: None))
        self.assertFalse(triage_run.is_ungrounded({}, lambda *a: None))


def _session(turns, **extra):
    return {"result": {"structuredContent": dict({"turns": turns}, **extra)}}


class TurnToolCalls(unittest.TestCase):
    def _count(self, resp=None, exc=None, sid="s", tid="t"):
        with mock.patch.object(a2a_client, "_post",
                               side_effect=exc, return_value=resp):
            return a2a_client.turn_tool_calls("http://x/mcp", sid, tid)

    def test_counts_matching_turn(self):
        turns = [{"task_id": "old", "tool_calls": [{"index": 0, "name": "a"}]},
                 {"task_id": "t", "tool_calls": [{"index": i, "name": "k"}
                                                  for i in range(9)]}]
        self.assertEqual(self._count(_session(turns)), 9)

    def test_absent_tool_calls_is_zero(self):
        # kagent omits the field on a turn with no calls (the 11-30 retry).
        self.assertEqual(self._count(_session([{"task_id": "t"}])), 0)

    def test_clipped_turn_is_unknown(self):
        self.assertIsNone(self._count(_session(
            [{"task_id": "t", "clipped": True}], truncated=True)))

    def test_turn_not_returned_is_unknown(self):
        self.assertIsNone(self._count(_session([{"task_id": "other"}])))

    def test_transport_failure_is_unknown(self):
        self.assertIsNone(self._count(exc=OSError("refused")))

    def test_missing_ids_skip_the_call(self):
        with mock.patch.object(a2a_client, "_post") as post:
            self.assertIsNone(a2a_client.turn_tool_calls("u", "", "t"))
            post.assert_not_called()


class CallAgentDetail(unittest.TestCase):
    def test_returns_turn_ids(self):
        resp = {"result": {"structuredContent": {
            "session_id": "s1", "task_id": "t1", "context_id": "c",
            "state": "TASK_STATE_COMPLETED", "text": "ALL CLEAR"}}}
        with mock.patch.object(a2a_client, "_post", return_value=resp):
            text, state, ids = a2a_client.call_agent_detail("u", "a", "p")
        self.assertEqual((text, state, ids),
                         ("ALL CLEAR", "completed",
                          {"session_id": "s1", "task_id": "t1"}))

    def test_call_agent_keeps_two_tuple(self):
        with mock.patch.object(a2a_client, "_post", side_effect=OSError("x")):
            text, state = a2a_client.call_agent("u", "a", "p")
        self.assertEqual(text, "")
        self.assertTrue(state.startswith("transport-error"))

    def test_every_prompt_carries_todays_date(self):
        # The local models have no clock: without this line the infra watcher
        # called a 5-day-old self-test "future -- likely clock skew" (2026-12-07).
        with mock.patch.object(a2a_client, "_post", side_effect=OSError("x")) as post, \
                mock.patch.object(a2a_client, "date_preamble", return_value="DATE\n\n"):
            a2a_client.call_agent("u", "a", "the task")
        sent = post.call_args[0][1]["params"]["arguments"]["message"]
        self.assertEqual(sent, "DATE\n\nthe task")


class DatePreamble(unittest.TestCase):
    def test_names_weekday_date_and_zone(self):
        import datetime
        now = datetime.datetime(2026, 12, 7, 0, 12)
        line = a2a_client.date_preamble(now)
        self.assertIn("today is Monday 2026-12-07", line)
        self.assertIn("America/New_York", line) if a2a_client._ET else None
        self.assertTrue(line.endswith("\n\n"))

    def test_computed_at_call_time_not_import_time(self):
        import datetime
        a = a2a_client.date_preamble(datetime.datetime(2026, 12, 7, 23, 59))
        b = a2a_client.date_preamble(datetime.datetime(2026, 12, 8, 0, 1))
        self.assertIn("2026-12-07", a)
        self.assertIn("2026-12-08", b)


# A failed task's text once LiteLLM's pre-call check rejects an over-window
# prompt. The LiteLLM message is verbatim from its log (2026-12-04 18:13 ET,
# after home-ops#16667); the kagent "llm error response" wrapper is modelled on
# the STREAM_ERROR replies seen in storage-operator sessions.
OVERFLOW_TEXT = ('llm error response (code 400): "litellm.ContextWindowExceededError: '
                 'litellm.BadRequestError: litellm._pre_call_checks: Context Window '
                 'exceeded for given call. No models have context window large '
                 'enough for this call."')
VLLM_OVERFLOW_TEXT = ("This model's maximum context length is 131072 tokens. However, "
                      "your prompt contains at least 131073 input tokens")


class ContextOverflow(unittest.TestCase):
    def test_overflow_is_not_backend_unavailable(self):
        for t in (OVERFLOW_TEXT, VLLM_OVERFLOW_TEXT):
            self.assertTrue(a2a_client.is_context_overflow(t, "failed"))
            self.assertFalse(a2a_client.is_backend_unavailable(t, "failed"))

    def test_real_backend_outage_still_requeues(self):
        for t in ("", 'llm error response (code STREAM_ERROR): "connection refused"',
                  "litellm.ServiceUnavailableError: no deployments available"):
            self.assertFalse(a2a_client.is_context_overflow(t, "failed"))
            self.assertTrue(a2a_client.is_backend_unavailable(t, "failed"))
        self.assertTrue(a2a_client.is_backend_unavailable(
            "", "transport-error: TimeoutError('timed out')"))

    def test_completed_reply_mentioning_context_window_is_not_overflow(self):
        self.assertFalse(a2a_client.is_context_overflow(
            "ALL CLEAR\nNo context window exceeded issues found.", "completed"))

    def test_overflow_run_ends_once_without_requeue_or_reask(self):
        calls = []

        def fake(*_a, **_k):
            calls.append(1)
            return OVERFLOW_TEXT, "failed", {}

        with mock.patch.object(a2a_client, "call_agent_detail", side_effect=fake), \
                mock.patch.object(triage_run, "notify_email") as mail, \
                mock.patch.object(triage_run.time, "sleep") as slp, \
                mock.patch.object(triage_run, "log") as log:
            rc = triage_run.main()
        self.assertEqual(rc, 0)
        self.assertEqual(len(calls), 1)
        mail.assert_not_called()
        slp.assert_not_called()
        logged = " ".join(str(c.args[0]) for c in log.call_args_list)
        self.assertIn("TRIAGE_RESULT=overflow", logged)

    BARE_400 = ("agent run failed: OpenAI chat completion request failed: "
                "OpenAI API error: 400 Bad Request")

    def test_bare_400_is_probable_overflow_not_backend_or_definitive(self):
        self.assertTrue(a2a_client.is_probable_overflow(self.BARE_400, "failed"))
        self.assertFalse(a2a_client.is_probable_overflow(self.BARE_400, "completed"))
        self.assertFalse(a2a_client.is_context_overflow(self.BARE_400, "failed"))
        self.assertFalse(a2a_client.is_backend_unavailable(self.BARE_400, "failed"))

    def _run(self, replies):
        prompts = []

        def fake(_url, _agent, prompt, **_k):
            prompts.append(prompt)
            return replies[min(len(prompts), len(replies)) - 1]

        with mock.patch.object(a2a_client, "call_agent_detail", side_effect=fake), \
                mock.patch.object(triage_run, "notify_email") as mail, \
                mock.patch.object(triage_run, "is_ungrounded", return_value=False), \
                mock.patch.object(triage_run.time, "sleep") as slp, \
                mock.patch.object(triage_run, "log") as log:
            rc = triage_run.main()
        logged = " ".join(str(c.args[0]) for c in log.call_args_list)
        return rc, prompts, mail, slp, logged

    def test_bare_400_twice_reasks_once_then_reports_overflow(self):
        rc, prompts, mail, slp, logged = self._run([(self.BARE_400, "failed", {})])
        self.assertEqual(rc, 0)
        self.assertEqual(len(prompts), 2)
        self.assertFalse(prompts[0].startswith(triage_run.OVERFLOW_PREFACE))
        self.assertTrue(prompts[1].startswith(triage_run.OVERFLOW_PREFACE))
        mail.assert_not_called()
        slp.assert_not_called()
        self.assertIn("TRIAGE_RESULT=overflow", logged)

    def test_bare_400_at_window_end_still_gets_a_reask_budget(self):
        # 2026-12-13: the 400 landed with the backend window already spent, the
        # re-ask hit one slow model call, and the run logged `error`. The re-ask
        # now gets its own per-call budget, so a transient timeout is requeued.
        with mock.patch.dict(os.environ, {"BACKEND_RETRY_SECONDS": "0"}):
            rc, prompts, mail, _slp, logged = self._run([
                (self.BARE_400, "failed", {}),
                ("", "transport-error: TimeoutError('timed out')", {}),
                ("ALL CLEAR", "completed", {})])
        self.assertEqual(len(prompts), 3)
        self.assertIn("TRIAGE_RESULT=allclear", logged)
        self.assertNotIn("TRIAGE_RESULT=error", logged)

    def test_bare_400_then_all_clear_recovers(self):
        rc, prompts, mail, _slp, logged = self._run(
            [(self.BARE_400, "failed", {}), ("ALL CLEAR", "completed", {})])
        self.assertEqual(len(prompts), 2)
        mail.assert_not_called()
        self.assertIn("TRIAGE_RESULT=allclear", logged)


if __name__ == "__main__":
    unittest.main()
