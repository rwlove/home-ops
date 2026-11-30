"""Tests for cilium_verify.py -- run: python3 -m unittest test_cilium_verify

Regression bodies are the two false network-triage pages of 2026-11-28 (Hubble
observer ring buffer read as flow-table exhaustion).
"""
import os
import unittest

# triage_run reads its required env at import time.
for _k in ("AGENT_URL", "AGENT", "AGENT_NAME", "TITLE", "PROMPT"):
    os.environ.setdefault(_k, "test")

import cilium_verify  # noqa: E402
import triage_run  # noqa: E402

EMAIL_1 = (
    "PROBLEM: **Cilium flow table 100% exhausted on all 11 nodes** — Hubble "
    "shows 720,885 current/max flows (65,535 per node), with 2,657 flows/s. "
    "All nodes are saturated: new connections will fail until entries expire. "
    "All 11 BGP sessions established, all certs healthy.\n\n"
    "**Proposed fix:** Increase `bpf-lb-map-max` in the `cilium-config` "
    "ConfigMap (currently `65536`) to `262144`."
)
EMAIL_2 = (
    "PROBLEM:\n\n"
    "**Hubble flow table saturated (100%)** — `Current/Max Flows: "
    "720,885/720,885` with 2,893.70 flows/s. The eBPF flow table is fully "
    "exhausted, which will cause Cilium to drop new L3/L4 flow entries.\n\n"
    "*Proposed fix:* Increase the flow table capacity by editing the "
    "`cilium-config` ConfigMap (key: `bpf-map-dynamic-size-ratio`, currently "
    "`0.0025`) to a larger ratio (e.g. `0.005`)."
)


def _prom(pressure=0.1, lost=0.0, drops=None):
    def q(expr):
        if "pressure" in expr:
            return [pressure]
        if "lost_events" in expr:
            return [lost]
        return [] if drops is None else [drops]
    return q


class LostEventsQuery(unittest.TestCase):
    def test_excludes_ring_buffer_source(self):
        self.assertIn('source!="hubble_ring_buffer"', cilium_verify.Q_LOST)


class Suppress(unittest.TestCase):
    def test_email_1_fully_suppressed(self):
        out = cilium_verify.suppress_false_exhaustion(EMAIL_1, query=_prom())
        self.assertNotIn("bpf-lb-map-max", out)
        self.assertTrue(triage_run.is_empty_finding(out))

    def test_email_2_fully_suppressed(self):
        out = cilium_verify.suppress_false_exhaustion(EMAIL_2, query=_prom())
        self.assertNotIn("bpf-map-dynamic-size-ratio", out)
        self.assertTrue(triage_run.is_empty_finding(out))

    def test_unrelated_finding_survives(self):
        body = EMAIL_2 + "\n\n- **BGP** peer down on node-a for 2h."
        out = cilium_verify.suppress_false_exhaustion(body, query=_prom())
        self.assertIn("BGP", out)
        self.assertNotIn("flow table", out)
        self.assertFalse(triage_run.is_empty_finding(out))

    def test_fix_chunk_not_following_claim_kept(self):
        body = ("- **BGP** peer down on node-a.\n\n"
                "Proposed fix: restart the peer session.")
        out = cilium_verify.suppress_false_exhaustion(body, query=_prom())
        self.assertEqual(out, body)

    def test_real_pressure_keeps_body(self):
        out = cilium_verify.suppress_false_exhaustion(
            EMAIL_2, query=_prom(pressure=0.95))
        self.assertEqual(out, EMAIL_2)

    def test_real_lost_events_keep_body(self):
        out = cilium_verify.suppress_false_exhaustion(
            EMAIL_2, query=_prom(lost=12.0))
        self.assertEqual(out, EMAIL_2)

    def test_insertion_drops_keep_body(self):
        out = cilium_verify.suppress_false_exhaustion(
            EMAIL_2, query=_prom(drops=4.0))
        self.assertEqual(out, EMAIL_2)

    def test_prom_failure_keeps_body(self):
        def boom(expr):
            raise OSError("unreachable")
        self.assertEqual(
            cilium_verify.suppress_false_exhaustion(EMAIL_2, query=boom), EMAIL_2)


# The BGP item of the 2026-11-30 12:45 ET network-triage email (an ungrounded
# retry) and the 2026-11-09 misread of the same condition.
BGP_1130 = (
    "- Cilium BGP: 4 peers listed but all 4 show `MissingAuthSecret` condition "
    "status `True` — no authentication configured on any peer. While this is "
    "likely intentional on a trusted LAN, the CRs report a firing condition. "
    "Propose: human to confirm auth posture; if intentional, add a comment to "
    "the BGP config to suppress the alert."
)
BGP_1109 = (
    "**BGP PeerConfig lacks auth** — status MissingAuthSecret on 10 nodes.\n\n"
    "**Proposed fix:** add an MD5 authSecretRef to the peer config."
)
OMADA = "- Omada: one AP offline for 3h. Propose: power-cycle it (human-only)."


def _bgp(states=(1.0,) * 11):
    return lambda expr: list(states)


class BgpAuth(unittest.TestCase):
    def test_session_query_spans_window(self):
        self.assertIn("min_over_time", cilium_verify.Q_BGP_SESSIONS)

    def test_1130_item_dropped_rest_kept(self):
        body = "PROBLEM:\n\n" + BGP_1130 + "\n\n" + OMADA
        out = cilium_verify.suppress_false_bgp_auth(body, query=_bgp())
        self.assertNotIn("MissingAuthSecret", out)
        self.assertIn("Omada", out)

    def test_1109_claim_and_fix_dropped(self):
        out = cilium_verify.suppress_false_bgp_auth(
            "PROBLEM:\n\n" + BGP_1109, query=_bgp())
        self.assertNotIn("MD5", out)
        self.assertTrue(triage_run.is_empty_finding(out))

    def test_session_down_keeps_body(self):
        body = "PROBLEM:\n\n" + BGP_1130
        out = cilium_verify.suppress_false_bgp_auth(
            body, query=_bgp((1.0,) * 10 + (0.0,)))
        self.assertEqual(out, body)

    def test_no_series_keeps_body(self):
        body = "PROBLEM:\n\n" + BGP_1130
        self.assertEqual(
            cilium_verify.suppress_false_bgp_auth(body, query=_bgp(())), body)

    def test_prom_failure_keeps_body(self):
        def boom(expr):
            raise OSError("unreachable")
        body = "PROBLEM:\n\n" + BGP_1130
        self.assertEqual(
            cilium_verify.suppress_false_bgp_auth(body, query=boom), body)

    def test_routing_symptom_never_dropped(self):
        body = ("PROBLEM:\n\n- BGP: the LB pool route is not advertised to the "
                "gateway; MD5 is not configured. Propose: check the "
                "advertisement selector.")
        self.assertEqual(
            cilium_verify.suppress_false_bgp_auth(body, query=_bgp()), body)

    def test_non_bgp_untouched(self):
        body = "PROBLEM:\n\n- Omada: admin password expires in 3 days."
        self.assertEqual(
            cilium_verify.suppress_false_bgp_auth(body, query=_bgp()), body)


if __name__ == "__main__":
    unittest.main()
