"""Tests for cilium_verify.py -- run: python3 -m unittest test_cilium_verify

Regression bodies are the two false network-triage pages of 2026-11-28 (Hubble
observer ring buffer read as flow-table exhaustion), the BGP-auth pages of
2026-11-09/11-30, the 2026-12-06 Omada switch CPU-spike page, the 2026-12-09 BGP
received-routes page, the 2026-12-20 BGP advertised-routes page and the
2026-12-29 Omada "0 wireless clients" page.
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


# The 2026-12-29 07:03 ET network-triage email: the agent read the client
# fields of omada_getGlobalDashboardOverview (always 0, the endpoint carries no
# client data) while the omada-exporter counted 40 wireless / 147 wired.
CLIENTS_1229 = (
    "PROBLEM:\n\n"
    "- `omada/client_count=0` — 12 devices connected but 0 wireless clients; "
    "may indicate AP radios not broadcasting or no clients associated. "
    "Verify expected client presence."
)


def _clients(wireless=40.0, wired=146.0, n=60.0, devices=None, fail=False):
    devices = [("ap-a", "192.0.2.39"), ("switch-a", "192.0.2.3")] \
        if devices is None else devices
    modes = {"wireless": wireless, "wired": wired}

    def q(expr):
        if fail:
            raise OSError("prometheus down")
        if expr == cilium_verify.Q_CLIENT_MIN:
            return [({"connection_mode": m}, v) for m, v in modes.items()
                    if v is not None]
        if expr == cilium_verify.Q_CLIENT_SAMPLES:
            return [({"connection_mode": m}, n) for m, v in modes.items()
                    if v is not None]
        if expr == cilium_verify.Q_CLIENT_DEVICES:
            return [({"device_name": d, "device_ip": ip}, 1.0)
                    for d, ip in devices]
        raise AssertionError(expr)
    return q


class ClientCount(unittest.TestCase):
    def test_queries_take_the_window_minimum(self):
        self.assertIn("min_over_time", cilium_verify.Q_CLIENT_MIN)
        self.assertIn("[30m:]", cilium_verify.Q_CLIENT_SAMPLES)

    def test_1229_email_fully_suppressed(self):
        out = cilium_verify.suppress_false_client_count(
            CLIENTS_1229, query=_clients())
        self.assertNotIn("client", out)
        self.assertTrue(triage_run.is_empty_finding(out))

    def test_claim_and_fix_dropped_rest_kept(self):
        body = ("PROBLEM:\n\n**Zero wireless clients on the site**\n\n"
                "**Proposed fix:** power-cycle the APs.\n\n" + OMADA)
        out = cilium_verify.suppress_false_client_count(body, query=_clients())
        self.assertNotIn("wireless", out)
        self.assertNotIn("power-cycle the APs", out)
        self.assertIn("AP offline", out)

    def test_claims(self):
        for c in ("Omada reports 0 wireless clients.",
                  "No clients associated with any AP.",
                  "wirelessClientNum: 0 on the dashboard.",
                  "client count is 0.",
                  "Clients: none connected to Wi-Fi."):
            self.assertTrue(cilium_verify.is_client_count_claim(c), c)

    def test_not_claims(self):
        for c in ("40 wireless clients connected.",
                  "10 clients on the guest SSID.",
                  "client_count=0.5 ratio.",
                  "ap-a offline: 0 clients since 06:00.",
                  "Omada: admin password expires in 3 days."):
            self.assertFalse(cilium_verify.is_client_count_claim(c), c)

    def test_real_zero_wireless_kept(self):
        self.assertEqual(cilium_verify.suppress_false_client_count(
            CLIENTS_1229, query=_clients(wireless=0.0)), CLIENTS_1229)

    def test_mode_is_respected(self):
        body = "PROBLEM:\n\n- 0 wired clients on the site."
        self.assertEqual(cilium_verify.suppress_false_client_count(
            body, query=_clients(wired=0.0)), body)
        out = cilium_verify.suppress_false_client_count(
            body, query=_clients(wireless=0.0))
        self.assertTrue(triage_run.is_empty_finding(out))

    def test_total_when_no_mode_named(self):
        body = "PROBLEM:\n\n- The site has no clients connected."
        out = cilium_verify.suppress_false_client_count(
            body, query=_clients(wireless=0.0))
        self.assertTrue(triage_run.is_empty_finding(out))
        self.assertEqual(cilium_verify.suppress_false_client_count(
            body, query=_clients(wireless=0.0, wired=0.0)), body)

    def test_missing_mode_series_keeps_body(self):
        self.assertEqual(cilium_verify.suppress_false_client_count(
            CLIENTS_1229, query=_clients(wireless=None)), CLIENTS_1229)

    def test_named_device_keeps_body(self):
        for body in ("PROBLEM:\n\n- ap-a has 0 wireless clients.",
                     "PROBLEM:\n\n- The AP at 192.0.2.39 has 0 clients."):
            self.assertEqual(cilium_verify.suppress_false_client_count(
                body, query=_clients()), body)

    def test_too_few_samples_keeps_body(self):
        self.assertEqual(cilium_verify.suppress_false_client_count(
            CLIENTS_1229, query=_clients(n=2.0)), CLIENTS_1229)

    def test_prom_failure_keeps_body(self):
        self.assertEqual(cilium_verify.suppress_false_client_count(
            CLIENTS_1229, query=_clients(fail=True)), CLIENTS_1229)

    def test_no_prom_url_keeps_body(self):
        os.environ.pop("PROM_URL", None)
        self.assertEqual(cilium_verify.suppress_false_client_count(
            CLIENTS_1229), CLIENTS_1229)

    def test_gate_body_wired(self):
        os.environ["OMADA_VERIFY_CLIENTS"] = "true"
        os.environ["PROM_URL"] = "http://prom.invalid"
        orig = cilium_verify._query_series
        cilium_verify._query_series = lambda url, expr: _clients()(expr)
        try:
            out = triage_run.gate_body(CLIENTS_1229)
        finally:
            cilium_verify._query_series = orig
            os.environ.pop("OMADA_VERIFY_CLIENTS")
            os.environ.pop("PROM_URL")
        self.assertTrue(triage_run.is_empty_finding(out))

    def test_recheck_gate_drops_item(self):
        os.environ["OMADA_VERIFY_CLIENTS"] = "true"
        os.environ["PROM_URL"] = "http://prom.invalid"
        orig = cilium_verify._query_series
        cilium_verify._query_series = lambda url, expr: _clients()(expr)
        try:
            items = [{"origin": "recheck",
                      "desc": CLIENTS_1229.split("- ", 1)[1]}]
            self.assertEqual(triage_run.gate_recheck_items(items), [])
        finally:
            cilium_verify._query_series = orig
            os.environ.pop("OMADA_VERIFY_CLIENTS")
            os.environ.pop("PROM_URL")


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


# 2026-12-12 07:01 ET: the two RECHECK lines mailed after the same run's
# PROBLEM versions were dropped (keys invented). Neither carries the
# exhaustion word / route count the PROBLEM-mode regexes need.
RECHECK_FLOW_1212 = ("PROBLEM:\n- Cilium flow table utilization — monitor if it "
                     "stabilizes after capacity is adjusted.")
RECHECK_ROUTES_1212 = ("PROBLEM:\n- worker7 BGP received routes — check if routes "
                       "start populating within hours.")


class RecheckMode(unittest.TestCase):
    def test_1212_lines_are_not_problem_mode_claims(self):
        # Why recheck mode exists: the default regexes miss both lines.
        self.assertFalse(cilium_verify.is_flow_exhaustion_claim(RECHECK_FLOW_1212))
        self.assertFalse(cilium_verify.is_bgp_routes_claim(RECHECK_ROUTES_1212))

    def test_1212_flow_line_suppressed(self):
        out = cilium_verify.suppress_false_exhaustion(
            RECHECK_FLOW_1212, query=_prom(), recheck=True)
        self.assertTrue(triage_run.is_empty_finding(out))

    def test_1212_flow_line_real_pressure_kept(self):
        self.assertEqual(cilium_verify.suppress_false_exhaustion(
            RECHECK_FLOW_1212, query=_prom(pressure=0.95), recheck=True),
            RECHECK_FLOW_1212)

    def test_1212_flow_line_insertion_drops_kept(self):
        self.assertEqual(cilium_verify.suppress_false_exhaustion(
            RECHECK_FLOW_1212, query=_prom(drops=4.0), recheck=True),
            RECHECK_FLOW_1212)

    def test_1212_routes_line_suppressed(self):
        out = cilium_verify.suppress_false_bgp_routes(
            RECHECK_ROUTES_1212, query=_routes(), recheck=True)
        self.assertTrue(triage_run.is_empty_finding(out))

    def test_1212_routes_line_real_zero_kept(self):
        self.assertEqual(cilium_verify.suppress_false_bgp_routes(
            RECHECK_ROUTES_1212, query=_routes({"worker7": 0.0}), recheck=True),
            RECHECK_ROUTES_1212)

    def test_flow_line_mid_pressure_kept(self):
        # Judged before the wait on an instant reading: needs headroom.
        self.assertEqual(cilium_verify.suppress_false_exhaustion(
            RECHECK_FLOW_1212, query=_prom(pressure=0.6), recheck=True),
            RECHECK_FLOW_1212)

    def test_1212_routes_line_one_below_best_kept(self):
        # Recheck mode: every named node must hold the fleet best.
        self.assertEqual(cilium_verify.suppress_false_bgp_routes(
            RECHECK_ROUTES_1212, query=_routes({"worker7": 13.0}), recheck=True),
            RECHECK_ROUTES_1212)

    def test_real_findings_not_matched(self):
        # Warden's 2026-12-12 probe corpus: real issues the metrics say nothing
        # about. None may be read as a recheck-mode claim.
        for line in NOT_CLAIMS:
            with self.subTest(line=line):
                body = "PROBLEM:\n- " + line
                self.assertEqual(cilium_verify.suppress_false_exhaustion(
                    body, query=_prom(), recheck=True), body)
                self.assertEqual(cilium_verify.suppress_false_bgp_routes(
                    body, query=_routes(), recheck=True), body)

    def test_routes_line_unknown_node_untouched(self):
        body = "PROBLEM:\n- worker9 BGP received routes — re-check if they populate."
        self.assertEqual(cilium_verify.suppress_false_bgp_routes(
            body, query=_routes(), recheck=True), body)

    def test_1213_established_but_zero_suppressed_both_modes(self):
        for rc in (False, True):
            with self.subTest(recheck=rc):
                self.assertTrue(cilium_verify.is_bgp_routes_claim(
                    RECHECK_ROUTES_1213, rc))
                out = cilium_verify.suppress_false_bgp_routes(
                    RECHECK_ROUTES_1213, query=_routes(), recheck=rc)
                self.assertTrue(triage_run.is_empty_finding(out))

    def test_1213_real_zero_kept(self):
        self.assertEqual(cilium_verify.suppress_false_bgp_routes(
            RECHECK_ROUTES_1213, query=_routes({"worker7": 0.0}), recheck=True),
            RECHECK_ROUTES_1213)

    def test_1218_received_count_suppressed_both_modes(self):
        for rc in (False, True):
            with self.subTest(recheck=rc):
                self.assertTrue(cilium_verify.is_bgp_routes_claim(
                    RECHECK_ROUTES_1218, rc))
                out = cilium_verify.suppress_false_bgp_routes(
                    RECHECK_ROUTES_1218, query=_routes(val=12.0), recheck=rc)
                self.assertTrue(triage_run.is_empty_finding(out))

    def test_1218_real_zero_kept(self):
        for rc in (False, True):
            with self.subTest(recheck=rc):
                self.assertEqual(cilium_verify.suppress_false_bgp_routes(
                    RECHECK_ROUTES_1218, query=_routes({"worker7": 0.0}, 12.0),
                    recheck=rc), RECHECK_ROUTES_1218)

    def test_advertised_count_zero_not_a_claim(self):
        body = ("PROBLEM:\n- worker7 BGP advertised count is 0; the gateway "
                "sees no service routes from it.")
        self.assertFalse(cilium_verify.is_bgp_routes_claim(body))

    def test_established_zero_advertised_not_a_claim(self):
        body = ("PROBLEM:\n- worker7 BGP peer established but 0 routes "
                "advertised to the gateway.")
        self.assertFalse(cilium_verify.is_bgp_routes_claim(body))
        self.assertFalse(cilium_verify.is_bgp_routes_claim(body, True))


# 2026-12-13 07:03 ET: the RECHECK line mailed after the same run's PROBLEM
# version was dropped. No receive verb, so neither mode matched it.
RECHECK_ROUTES_1213 = (
    "PROBLEM:\n- worker7/example.test/CiliumBGPNodeConfig/BGP_peer — "
    "established but 0 routes; re-check in 4h to see if routes populate "
    "during convergence")



ADV_1220 = (
    "PROBLEM:\n\n"
    "- BGP advertised_routes: master2/worker4 advertise 10 routes, most nodes "
    "at 8 — verify if this reflects intentional extra prefixes (LoadBalancer "
    "pools, additional static routes) and document baseline."
)
ADV_NODES = ["master1", "master2", "master3", "spark"] + [
    "worker%d" % i for i in range(1, 8)]


def _svc(ns, name, policy, ip="192.0.2.10"):
    return {"metadata": {"namespace": ns, "name": name},
            "spec": {"type": "LoadBalancer", "externalTrafficPolicy": policy},
            "status": {"loadBalancer": {"ingress": [{"ip": ip}]}}}


def _slice(ns, name, nodes, ready=True):
    return {"metadata": {"namespace": ns, "labels": {
                "kubernetes.io/service-name": name}},
            "endpoints": [{"nodeName": n + ".example.test",
                           "conditions": {"ready": ready}} for n in nodes]}


# The 2026-12-20 shape: 8 Cluster-policy LB services, plus 4 Local ones whose
# ready endpoints sit on master2+worker4 (x2), worker1+worker2, worker6.
ADV_SERVICES = [_svc("ns", "c%d" % i, "Cluster") for i in range(8)] + [
    _svc("net", "gw-ext", "Local"), _svc("net", "gw-int", "Local"),
    _svc("net", "dns", "Local"), _svc("home", "relay", "Local"),
    # Ignored: not a LoadBalancer, no IP yet, IPv6-only.
    {"metadata": {"namespace": "ns", "name": "ci"},
     "spec": {"type": "ClusterIP"}},
    {"metadata": {"namespace": "ns", "name": "pending"},
     "spec": {"type": "LoadBalancer"}, "status": {}},
    _svc("ns", "v6", "Cluster", ip="2001:db8::1")]
ADV_SLICES = [
    _slice("net", "gw-ext", ["master2", "worker4"]),
    _slice("net", "gw-int", ["master2", "worker4"]),
    _slice("net", "dns", ["worker1", "worker2"]),
    _slice("home", "relay", ["worker6"]),
    _slice("home", "relay", ["worker3"], ready=False),
    _slice("ns", "c0", ADV_NODES)]
ADV_LIVE = {"master2": 10.0, "worker4": 10.0, "worker1": 9.0, "worker2": 9.0,
            "worker6": 9.0}


def _adv(overrides=None):
    vals = {n: ADV_LIVE.get(n, 8.0) for n in ADV_NODES}
    vals.update(overrides or {})

    def q(expr):
        return [({"node": n + ".example.test", "afi": "ipv4"}, v)
                for n, v in vals.items()]
    return q


def _k8s(path):
    return ADV_SERVICES if "services" in path else ADV_SLICES


class BgpAdvertised(unittest.TestCase):
    def test_expected_counts(self):
        exp = cilium_verify.expected_advertised(ADV_SERVICES, ADV_SLICES)
        self.assertEqual(exp[None], 8)
        self.assertEqual(exp["master2"], 2)
        self.assertEqual(exp["worker6"], 1)
        self.assertNotIn("worker3", exp)  # not-ready endpoint

    def test_1220_email_fully_suppressed(self):
        self.assertTrue(cilium_verify.is_bgp_advertised_claim(ADV_1220))
        out = cilium_verify.suppress_false_bgp_advertised(
            ADV_1220, query=_adv(), k8s=_k8s)
        self.assertNotIn("master2", out)
        self.assertTrue(triage_run.is_empty_finding(out))

    def test_rest_of_body_kept(self):
        out = cilium_verify.suppress_false_bgp_advertised(
            ADV_1220 + "\n\n" + OMADA, query=_adv(), k8s=_k8s)
        self.assertNotIn("master2", out)
        self.assertIn("AP offline", out)

    def test_lost_cluster_vip_keeps_body(self):
        self.assertEqual(cilium_verify.suppress_false_bgp_advertised(
            ADV_1220, query=_adv({"worker5": 7.0}), k8s=_k8s), ADV_1220)

    def test_stale_extra_route_keeps_body(self):
        self.assertEqual(cilium_verify.suppress_false_bgp_advertised(
            ADV_1220, query=_adv({"worker7": 9.0}), k8s=_k8s), ADV_1220)

    def test_named_node_without_series_keeps_body(self):
        body = ADV_1220.replace("worker4", "worker9")
        self.assertEqual(cilium_verify.suppress_false_bgp_advertised(
            body, query=_adv(), k8s=_k8s), body)

    def test_k8s_failure_keeps_body(self):
        def boom(path):
            raise OSError("no token")
        self.assertEqual(cilium_verify.suppress_false_bgp_advertised(
            ADV_1220, query=_adv(), k8s=boom), ADV_1220)

    def test_empty_vector_keeps_body(self):
        self.assertEqual(cilium_verify.suppress_false_bgp_advertised(
            ADV_1220, query=lambda expr: [], k8s=_k8s), ADV_1220)

    def test_no_prom_url_keeps_body(self):
        os.environ.pop("PROM_URL", None)
        self.assertEqual(
            cilium_verify.suppress_false_bgp_advertised(ADV_1220), ADV_1220)

    def test_not_claims(self):
        for body in (
            "- BGP: 192.0.2.13 is not advertised from worker4, other nodes "
            "advertise 8 routes.",
            "- BGP: worker4 advertises 10 routes but the session is idle, "
            "fewer than others.",
            "- BGP: master2 advertised routes missing compared to other nodes.",
            "- BGP: worker7 received 0 routes (others receive 12).",
        ):
            self.assertFalse(cilium_verify.is_bgp_advertised_claim(body), body)

    def test_codespan_claim(self):
        self.assertTrue(cilium_verify.is_bgp_advertised_claim(
            "- `advertised_routes` on worker4 is `10`, higher than the "
            "other nodes' `8`."))

    def test_recheck_gate_drops_item(self):
        os.environ["CILIUM_VERIFY_BGP_ADVERTISED"] = "true"
        os.environ["PROM_URL"] = "http://prom.invalid"
        orig_q, orig_k = cilium_verify._query_series, cilium_verify._k8s_items
        cilium_verify._query_series = lambda url, expr: _adv()(expr)
        cilium_verify._k8s_items = _k8s
        try:
            items = [{"origin": "recheck", "desc": ADV_1220.split("- ", 1)[1]}]
            self.assertEqual(triage_run.gate_recheck_items(items), [])
        finally:
            cilium_verify._query_series = orig_q
            cilium_verify._k8s_items = orig_k
            os.environ.pop("CILIUM_VERIFY_BGP_ADVERTISED")
            os.environ.pop("PROM_URL")


class ObservedPodFault(unittest.TestCase):
    # Warden probe 2026-12-12: real relay faults were read as ring-buffer
    # exhaustion claims in PROBLEM mode and dropped on CT-map health.
    REAL = [
        "PROBLEM:\n- Hubble relay flow buffer dropping events to the UI - relay "
        "pod restarted 3x; re-check relay.",
        "PROBLEM:\n- Hubble flow table on worker1 shows 100% with lost events "
        "and the relay is OOMing; re-check relay memory.",
        "PROBLEM:\n- Conntrack table full on worker3 and cilium-agent "
        "OOMKilled (2 restarts in 1h).",
        "PROBLEM:\n- hubble-relay in CrashLoopBackOff; flows show 100% "
        "dropped in the UI.",
    ]

    def test_real_faults_kept_both_modes(self):
        for body in self.REAL:
            for rc in (False, True):
                with self.subTest(body=body, recheck=rc):
                    self.assertEqual(cilium_verify.suppress_false_exhaustion(
                        body, query=_prom(), recheck=rc), body)

    def test_imperative_restart_still_a_claim(self):
        body = ("PROBLEM:\n- **Hubble flow table at 100% capacity** on all "
                "nodes. Propose restarting hubble-relay to clear it.")
        out = cilium_verify.suppress_false_exhaustion(body, query=_prom())
        self.assertTrue(triage_run.is_empty_finding(out))

NOT_CLAIMS = [
    "Hubble flows show policy drops from ns-a to ns-b on TCP/5432 — re-check "
    "whether the CNP denies it.",
    "conntrack entries for DNS on worker3 time out — re-check resolver latency.",
    "conntrack table entries for UDP/53 timing out on worker3 - DNS latency "
    "up; re-check.",
    "CT map garbage collection interval on worker5 keeps shrinking "
    "(cilium-agent log); re-check GC.",
    "BPF map for policy on worker2 at 92% of its entries (cilium_policy_map "
    "size); raise policy-map-max.",
    "bpf map lb4_services_v2 near capacity after adding 40 Services; raise "
    "bpf-lb-map-max.",
    "NAT table exhaustion on worker6 egress gateway - SNAT port allocation "
    "failures in agent log; check egress gw.",
    "65535 open connections on the ingress pod; check for connection leak.",
    "worker7 BGP advertised routes missing the new LB IP — re-check after the "
    "pool sync.",
    "worker7 BGP session idle, received routes stale — re-check the peer.",
    "worker4 BGP received routes dropped from 14 to 13 after the gateway "
    "config push; re-check whether the LB pool route came back.",
    "worker2 BGP learned routes include a stale 10.9.0.0/24 from the old "
    "VLAN; re-check after gateway route cleanup.",
    "spark BGP received routes but default route missing from kernel table; "
    "re-check route install.",
    "BGP received routes on all nodes show the wrong next-hop after gateway "
    "swap; verify next-hop.",
    "master2 BGP routes received from the gateway are not being installed; "
    "re-check.",
    "worker7 BGP received routes from gateway are a different set than the "
    "other nodes (missing the 10.20 pod CIDR); re-check.",
    "CoreDNS SERVFAIL rate spiking on the internal zone; re-check upstream "
    "forwarder.",
]


# The 2026-11-30 live e2e: on-demand vLLM StatefulSets are replicas: 0 in Git.
EMAIL_ZR = (
    "PROBLEM:\n\n"
    "- **HTTPRoute `vllm-coder-spark` has no ready endpoints** — the backend "
    "Service has zero endpoints, so requests will fail.\n\n"
    "**Proposed fix:** check the vllm-coder-spark pods and restart them.\n\n"
    "- **Certificate `foo-tls` expires in 6 days** — renewal is stuck."
)


def _zr_prom(sts=None, deploy=None, services=None, fail=False):
    sts = {"vllm-coder-spark": [0.0], "vllm-llm4decompile-spark": [0.0]} \
        if sts is None else sts
    deploy = {"web": [2.0]} if deploy is None else deploy
    services = ["vllm-coder-spark", "vllm-llm4decompile-spark", "web"] \
        if services is None else services

    def q(expr):
        if fail:
            raise OSError("prometheus down")
        if expr == cilium_verify.Q_ZR_STS:
            return [({"statefulset": n}, v) for n, vs in sts.items()
                    for v in vs]
        if expr == cilium_verify.Q_ZR_DEPLOY:
            return [({"deployment": n}, v) for n, vs in deploy.items()
                    for v in vs]
        if expr == cilium_verify.Q_ZR_SERVICES:
            return [({"service": n}, 1.0) for n in services]
        raise AssertionError(expr)
    return q


class ZeroReplicaRoutes(unittest.TestCase):
    def test_zero_replica_claim_and_fix_dropped_rest_kept(self):
        out = cilium_verify.suppress_false_zero_replica_routes(
            EMAIL_ZR, query=_zr_prom())
        self.assertNotIn("no ready endpoints", out)
        self.assertNotIn("Proposed fix", out)
        self.assertIn("foo-tls", out)

    def test_replicas_above_zero_kept(self):
        out = cilium_verify.suppress_false_zero_replica_routes(
            EMAIL_ZR, query=_zr_prom(sts={"vllm-coder-spark": [1.0]}))
        self.assertEqual(out, EMAIL_ZR)

    def test_mixed_namespaces_kept(self):
        out = cilium_verify.suppress_false_zero_replica_routes(
            EMAIL_ZR, query=_zr_prom(sts={"vllm-coder-spark": [0.0, 1.0]}))
        self.assertEqual(out, EMAIL_ZR)

    def test_one_named_workload_running_keeps_chunk(self):
        body = ("PROBLEM:\n- HTTPRoutes `vllm-coder-spark` and `web` have no "
                "ready endpoints")
        out = cilium_verify.suppress_false_zero_replica_routes(
            body, query=_zr_prom())
        self.assertEqual(out, body)

    def test_unknown_workload_kept(self):
        body = "PROBLEM:\n- HTTPRoute `mystery-app` has no ready endpoints"
        out = cilium_verify.suppress_false_zero_replica_routes(
            body, query=_zr_prom())
        self.assertEqual(out, body)

    def test_named_service_without_workload_kept(self):
        body = ("PROBLEM:\n- HTTPRoute `vllm-coder-spark` -> Service "
                "`edge-proxy` has no ready endpoints")
        out = cilium_verify.suppress_false_zero_replica_routes(
            body, query=_zr_prom(services=["vllm-coder-spark", "edge-proxy"]))
        self.assertEqual(out, body)

    def test_lookup_failure_kept(self):
        out = cilium_verify.suppress_false_zero_replica_routes(
            EMAIL_ZR, query=_zr_prom(fail=True))
        self.assertEqual(out, EMAIL_ZR)

    def test_empty_vectors_kept(self):
        out = cilium_verify.suppress_false_zero_replica_routes(
            EMAIL_ZR, query=_zr_prom(sts={}, deploy={}, services=[]))
        self.assertEqual(out, EMAIL_ZR)

    def test_no_prom_url_kept(self):
        os.environ.pop("PROM_URL", None)
        out = cilium_verify.suppress_false_zero_replica_routes(EMAIL_ZR)
        self.assertEqual(out, EMAIL_ZR)

    def test_not_candidates(self):
        for c in ("HTTPRoute vllm-coder-spark is Accepted",
                  "Service vllm-coder-spark has no ready endpoints",
                  "Deployment web has no ready replicas"):
            self.assertFalse(cilium_verify.is_zero_replica_candidate(c), c)

    def test_gate_body_wired(self):
        os.environ["CILIUM_VERIFY_ZERO_REPLICAS"] = "true"
        os.environ["PROM_URL"] = "http://127.0.0.1:9"  # unreachable -> keep
        try:
            out = triage_run.gate_body(EMAIL_ZR)
        finally:
            os.environ.pop("CILIUM_VERIFY_ZERO_REPLICAS")
            os.environ.pop("PROM_URL")
        self.assertIn("no ready endpoints", out)


if __name__ == "__main__":
    unittest.main()

# 2026-12-18 19:02 ET: no "routes" word at all -- "received count" read off the
# CiliumBGPNodeConfig status, which holds the pre-UPDATE 0 written at session
# establish. Prometheus read 12 on every node.
RECHECK_ROUTES_1218 = (
    "PROBLEM:\n- worker7 BGP peering: re-read the CiliumBGPNodeConfig for "
    "worker7 after any config drift to see if the received count recovers to "
    "11 or remains 0.")
