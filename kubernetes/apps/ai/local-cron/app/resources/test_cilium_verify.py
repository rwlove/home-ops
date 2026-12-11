"""Tests for cilium_verify.py -- run: python3 -m unittest test_cilium_verify

Regression bodies are the two false network-triage pages of 2026-11-28 (Hubble
observer ring buffer read as flow-table exhaustion), the BGP-auth pages of
2026-11-09/11-30, the 2026-12-06 Omada switch CPU-spike page and the 2026-12-09 BGP
received-routes page.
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


# The 2026-12-06 12:45 ET network-triage email (pre-scrub; switch name and IP
# replaced with placeholders). Both items were false: CT/NAT pressure 9%, zero
# insertion drops; the named switch's 30m CPU average was 33%. It went out
# because a morning Hubble observer-queue burst held the flow gate "not
# confirmed", and "may indicate a broadcast storm" tripped the load gate's
# symptom guard.
EMAIL_1206 = (
    "PROBLEM:\n\n"
    "- **Hubble flow table at 100% capacity** — `hubble status` shows "
    "`Current/Max Flows: 720,885/720,885`. The `cilium-config` ConfigMap has "
    "no `flow-table-size` key; flow tables are sized by "
    "`bpf-map-dynamic-size-ratio: \"0.0025\"`. When full, Cilium cannot track "
    "new connections and will drop packets. **Proposed fix:** human-only — "
    "add `flow-table-size` or increase `bpf-map-dynamic-size-ratio` in the "
    "`cilium-config` ConfigMap to expand the flow table.\n"
    "- **switch-b CPU at 90%** — Omada reports `cpuUtil: 90` on the "
    "TL-SG2428P PoE switch (`switch-b`, IP 192.0.2.48). Sustained 90% CPU may "
    "indicate a broadcast storm or misconfiguration. **Proposed fix:** "
    "human-only — check switch interface counters for error/storm conditions "
    "and LLDP neighbor table; consider reboot if no clear cause."
)


# The 2026-12-11 07:05 ET network-triage email: the same misread phrased as a
# question, with no exhaustion word for _EXHAUST to match.
EMAIL_1211 = (
    "PROBLEM:\n\n"
    "Still present after a 15-minute re-check:\n\n"
    "- kube-system/cilium-config `bpf-map-dynamic-size-ratio` currently 0.0025 "
    "\u2014 confirm if this governs the 65,535 per-node cap or if a different "
    "parameter controls it"
)

def _prom(pressure=0.1, drops=None):
    def q(expr):
        if "pressure" in expr:
            return [pressure]
        return [] if drops is None else [drops]
    return q


class Signals(unittest.TestCase):
    def test_lost_events_not_a_signal(self):
        # Every hubble_lost_events_total source is observability loss, never a
        # datapath drop; querying it only kept false pages alive (11-28, 12-06).
        self.assertFalse(hasattr(cilium_verify, "Q_LOST"))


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

    def test_1206_flow_item_dropped_switch_item_kept(self):
        out = cilium_verify.suppress_false_exhaustion(EMAIL_1206, query=_prom())
        self.assertNotIn("bpf-map-dynamic-size-ratio", out)
        self.assertIn("switch-b CPU", out)

    def test_1211_question_form_suppressed(self):
        out = cilium_verify.suppress_false_exhaustion(EMAIL_1211, query=_prom())
        self.assertNotIn("65,535", out)
        self.assertTrue(triage_run.is_empty_finding(out))

    def test_1211_question_form_real_pressure_keeps_body(self):
        out = cilium_verify.suppress_false_exhaustion(
            EMAIL_1211, query=_prom(pressure=0.95))
        self.assertEqual(out, EMAIL_1211)

    def test_port_65535_untouched(self):
        body = "- **envoy** listener on port 65535 refused connections for 2h."
        out = cilium_verify.suppress_false_exhaustion(body, query=_prom())
        self.assertEqual(out, body)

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


# The 2026-12-06 06:46 ET network-triage email (pre-scrub, so the mgmt IP is
# still in the body; switch name and IP replaced with placeholders); the switch's 30m CPU average at that moment was 2.5%.
LOAD_1206 = (
    "PROBLEM:\n\n"
    "**switch-a CPU spike** — The SG2008P at 192.0.2.3 shows 89% CPU "
    "utilization (memory 53%). This is the only device in the Omada inventory "
    "exceeding 80% on any resource and may be degrading control-plane "
    "reachability to connected devices. Human-only: investigate switch "
    "health, check for misconfigured STP/routing loops or traffic anomalies "
    "on connected ports, and consider a scheduled reboot if no config change "
    "explains the load."
)


def _load(cpu=2.5, mem=53.0, n=6.0, name="switch-a", ip="192.0.2.3",
          extra=()):
    devs = [(name, ip, cpu, mem, n)] + list(extra)

    def q(expr):
        idx = 2 if "cpu" in expr and "avg" in expr else (
            3 if "mem" in expr else 4)
        return [({"device_name": d[0], "device_ip": d[1]}, d[idx])
                for d in devs]
    return q


class DeviceLoad(unittest.TestCase):
    def test_queries_average_the_window(self):
        self.assertIn("avg_over_time", cilium_verify.Q_LOAD_CPU)
        self.assertIn("[30m]", cilium_verify.Q_LOAD_MEM)

    def test_1206_email_fully_suppressed(self):
        out = cilium_verify.suppress_false_device_load(LOAD_1206, query=_load())
        self.assertNotIn("switch-a", out)
        self.assertTrue(triage_run.is_empty_finding(out))

    def test_named_by_ip_only(self):
        body = ("PROBLEM:\n\n- The switch at 192.0.2.3 is at 91% CPU. "
                "Propose: reboot it (human-only).")
        out = cilium_verify.suppress_false_device_load(body, query=_load())
        self.assertTrue(triage_run.is_empty_finding(out))

    def test_claim_and_fix_dropped_rest_kept(self):
        body = ("PROBLEM:\n\n**switch-a CPU at 89%**\n\n"
                "**Proposed fix:** reboot switch-a.\n\n" + OMADA)
        out = cilium_verify.suppress_false_device_load(body, query=_load())
        self.assertNotIn("switch-a", out)
        self.assertIn("AP offline", out)

    def test_sustained_cpu_keeps_body(self):
        self.assertEqual(cilium_verify.suppress_false_device_load(
            LOAD_1206, query=_load(cpu=85.0)), LOAD_1206)

    def test_sustained_memory_keeps_body(self):
        self.assertEqual(cilium_verify.suppress_false_device_load(
            LOAD_1206, query=_load(mem=92.0)), LOAD_1206)

    def test_too_few_samples_keeps_body(self):
        self.assertEqual(cilium_verify.suppress_false_device_load(
            LOAD_1206, query=_load(n=2.0)), LOAD_1206)

    def test_any_named_device_hot_keeps_chunk(self):
        body = ("PROBLEM:\n\n- switch-a and switch-b both above 80% "
                "CPU.")
        q = _load(extra=[("switch-b", "192.0.2.61", 88.0, 40.0, 6.0)])
        self.assertEqual(
            cilium_verify.suppress_false_device_load(body, query=q), body)

    def test_unknown_device_keeps_body(self):
        body = "PROBLEM:\n\n- switch-z CPU spike to 95%."
        self.assertEqual(
            cilium_verify.suppress_false_device_load(body, query=_load()), body)

    def test_ip_prefix_is_not_a_match(self):
        body = "PROBLEM:\n\n- Device 192.0.2.30 CPU spike to 95%."
        self.assertEqual(
            cilium_verify.suppress_false_device_load(body, query=_load()), body)

    def test_name_prefix_is_not_a_match(self):
        body = "PROBLEM:\n\n- switch-a-2 CPU spike to 95%."
        self.assertEqual(
            cilium_verify.suppress_false_device_load(body, query=_load()), body)

    def test_1206_switch_item_dropped(self):
        q = _load(name="switch-b", ip="192.0.2.48", cpu=33.0, mem=60.0)
        out = cilium_verify.suppress_false_device_load(EMAIL_1206, query=q)
        self.assertNotIn("switch-b", out)
        self.assertIn("Hubble flow table", out)

    def test_1206_email_fully_suppressed_by_both_gates(self):
        q = _load(name="switch-b", ip="192.0.2.48", cpu=33.0, mem=60.0)
        out = cilium_verify.suppress_false_exhaustion(EMAIL_1206, query=_prom())
        out = cilium_verify.suppress_false_device_load(out, query=q)
        self.assertTrue(triage_run.is_empty_finding(out))

    def test_detected_storm_never_dropped(self):
        body = ("PROBLEM:\n\n- switch-a CPU at 89%; broadcast storm detected "
                "on port 3.")
        self.assertEqual(
            cilium_verify.suppress_false_device_load(body, query=_load()), body)

    def test_observed_symptom_never_dropped(self):
        body = ("PROBLEM:\n\n- switch-a CPU at 89% and 3 cameras behind "
                "it are unreachable.")
        self.assertEqual(
            cilium_verify.suppress_false_device_load(body, query=_load()), body)

    def test_prom_failure_keeps_body(self):
        def boom(expr):
            raise OSError("unreachable")
        self.assertEqual(cilium_verify.suppress_false_device_load(
            LOAD_1206, query=boom), LOAD_1206)

    def test_no_prom_url_keeps_body(self):
        os.environ.pop("PROM_URL", None)
        self.assertEqual(
            cilium_verify.suppress_false_device_load(LOAD_1206), LOAD_1206)

    def test_non_load_untouched(self):
        body = "PROBLEM:\n\n" + OMADA
        self.assertEqual(
            cilium_verify.suppress_false_device_load(body, query=_load()), body)


# The BGP-routes item of the 2026-12-09 07:02 ET network-triage email (worker7
# right after its rename). Prometheus read 14 received routes on all 11 nodes
# for the whole session.
ROUTES_1209 = (
    "PROBLEM:\n\n"
    "- **worker7 BGP peer established but received 0 routes** (all other 10 "
    "nodes receive 13 routes). Propose: human-only — restart the cilium agent "
    "on worker7 or check the brain BGP neighbor config for the peer."
)
# 2026-12-09 19:04 ET: same false claim, but "received: 0" in a code span.
ROUTES_1209_CODESPAN = (
    "PROBLEM:\n\n"
    "- **master3 & worker6 BGP route loss**: Both nodes show established BGP "
    "sessions to the gateway but `received: 0` routes (all other nodes receive "
    "13). Established \u2260 exchanging routes. Proposed fix: human-only \u2014 "
    "SSH into the gateway and confirm it's advertising routes to master3/worker6."
)
_NODES = ["master%d" % i for i in (1, 2, 3)] + ["worker%d" % i for i in range(1, 9)]


def _routes(overrides=None, val=14.0):
    vals = {n: val for n in _NODES}
    vals.update(overrides or {})

    def q(expr):
        return [({"node": n + ".example.test", "pod": "cilium-x"}, v)
                for n, v in vals.items()]
    return q


class BgpRoutes(unittest.TestCase):
    def test_query_spans_window(self):
        self.assertIn("min_over_time", cilium_verify.Q_BGP_ROUTES)
        self.assertIn("received_routes", cilium_verify.Q_BGP_ROUTES)

    def test_1209_email_fully_suppressed(self):
        out = cilium_verify.suppress_false_bgp_routes(ROUTES_1209, query=_routes())
        self.assertNotIn("worker7", out)
        self.assertTrue(triage_run.is_empty_finding(out))

    def test_rest_of_body_kept(self):
        body = ROUTES_1209 + "\n\n" + OMADA
        out = cilium_verify.suppress_false_bgp_routes(body, query=_routes())
        self.assertNotIn("worker7", out)
        self.assertIn("AP offline", out)

    def test_codespan_claim_suppressed(self):
        self.assertTrue(cilium_verify.is_bgp_routes_claim(ROUTES_1209_CODESPAN))
        out = cilium_verify.suppress_false_bgp_routes(
            ROUTES_1209_CODESPAN, query=_routes())
        self.assertNotIn("master3", out)
        self.assertTrue(triage_run.is_empty_finding(out))

    def test_codespan_real_zero_keeps_body(self):
        self.assertEqual(cilium_verify.suppress_false_bgp_routes(
            ROUTES_1209_CODESPAN, query=_routes({"worker6": 0.0})),
            ROUTES_1209_CODESPAN)

    def test_real_zero_keeps_body(self):
        self.assertEqual(cilium_verify.suppress_false_bgp_routes(
            ROUTES_1209, query=_routes({"worker7": 0.0})), ROUTES_1209)

    def test_zero_on_other_node_does_not_keep_named_claim(self):
        out = cilium_verify.suppress_false_bgp_routes(
            ROUTES_1209, query=_routes({"worker3": 0.0}))
        self.assertTrue(triage_run.is_empty_finding(out))

    def test_far_below_fleet_keeps_body(self):
        self.assertEqual(cilium_verify.suppress_false_bgp_routes(
            ROUTES_1209, query=_routes({"worker7": 1.0})), ROUTES_1209)

    def test_query_failure_keeps_body(self):
        def boom(expr):
            raise OSError("unreachable")
        self.assertEqual(cilium_verify.suppress_false_bgp_routes(
            ROUTES_1209, query=boom), ROUTES_1209)

    def test_empty_vector_keeps_body(self):
        self.assertEqual(cilium_verify.suppress_false_bgp_routes(
            ROUTES_1209, query=lambda expr: []), ROUTES_1209)

    def test_no_node_named_requires_all_nodes_up(self):
        body = "PROBLEM:\n\n- BGP: a peer received no routes from the gateway."
        out = cilium_verify.suppress_false_bgp_routes(body, query=_routes())
        self.assertTrue(triage_run.is_empty_finding(out))
        self.assertEqual(cilium_verify.suppress_false_bgp_routes(
            body, query=_routes({"worker2": 0.0})), body)

    def test_unknown_node_keeps_body(self):
        body = "PROBLEM:\n\n- BGP: worker9 received 0 routes."
        self.assertEqual(
            cilium_verify.suppress_false_bgp_routes(body, query=_routes()), body)

    def test_node_name_prefix_is_not_a_match(self):
        body = "PROBLEM:\n\n- BGP: worker1 received 0 routes."
        out = cilium_verify.suppress_false_bgp_routes(
            body, query=_routes({"worker12": 0.0, "worker1": 14.0}))
        self.assertTrue(triage_run.is_empty_finding(out))

    def test_session_down_never_dropped(self):
        body = ("PROBLEM:\n\n- BGP session to the gateway on worker7 is not "
                "established; received 0 routes.")
        self.assertEqual(
            cilium_verify.suppress_false_bgp_routes(body, query=_routes()), body)

    def test_non_bgp_untouched(self):
        body = "PROBLEM:\n\n- The cache received 0 routes from nowhere."
        self.assertEqual(
            cilium_verify.suppress_false_bgp_routes(body, query=_routes()), body)

    def test_no_prom_url_keeps_body(self):
        os.environ.pop("PROM_URL", None)
        self.assertEqual(
            cilium_verify.suppress_false_bgp_routes(ROUTES_1209), ROUTES_1209)


if __name__ == "__main__":
    unittest.main()
