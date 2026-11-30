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

    def test_continuation_line_belongs_to_item(self):
        body = ("PROBLEM:\n- cert-manager: one cert renews tomorrow,\n"
                "  renewal already scheduled. All clear.\n"
                "- Omada: AP offline. Propose: power-cycle it.")
        out = triage_run.strip_benign_items(body)
        self.assertNotIn("renewal already scheduled", out)
        self.assertIn("Omada", out)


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


if __name__ == "__main__":
    unittest.main()
