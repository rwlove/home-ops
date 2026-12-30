"""Tests for bridge.py's send-gates: the extended-resource evidence + completeness gate,
the still-firing recheck, the VERDICT gate, and the TRANSIENT hold.

Run from this directory: python3 -m unittest test_bridge

Regression case: the 2026-11-29 "kagent enrichment: FluxHelmReleaseStalled" email.
A Pending pod's scheduler message said `Insufficient gpu.intel.com/i915`; the enrichment
read the taint/selector counts as a label problem and advised untainting a node. The real
cause was that every Intel node's `gpu.intel.com/i915` allocatable had dropped to 0 (the
device plugin had stopped registering with the kubelet). The fixture below is that
message plus the live node allocatable (0 on every Intel node, peak 3 over 7d).
"""
import os
import pathlib
import unittest
import urllib.parse
from unittest import mock

import bridge

# The per-alert cooldown would make one case's send silence the next case that reuses
# the payload. Off for every case except the Cooldown class, which turns it on.
bridge.ENRICH_COOLDOWN = 0

SCHED_MSG = (
    "0/11 nodes are available: 1 Insufficient gpu.intel.com/i915, 3 node(s) had "
    "untolerated taint(s), 7 node(s) didn't match Pod's node affinity/selector."
)

# The miss: names the resource, never checks its allocatable, advises untainting.
MISS_REPLY = (
    "FluxHelmReleaseStalled home/frigate: pod frigate-0 is Pending with FailedScheduling: "
    + SCHED_MSG
    + " This is a cluster capacity/label issue. Next step: identify which node(s) have "
    "ALL three labels the pod's nodeSelector requires and untaint it."
)

# A diagnosis that did the work: cites the allocatable and the plugin.
GOOD_REPLY = (
    "FluxHelmReleaseStalled home/frigate: frigate-0 is Pending. FailedScheduling says "
    "Insufficient gpu.intel.com/i915 and the one node matching the selector reports "
    "gpu.intel.com/i915 allocatable 0 (was 3): the Intel GPU device plugin is not "
    "advertising the resource. Next step: check the plugin pod's logs and Preempted events."
)

ADMISSION_REPLY = (
    "frigate-0 failed with UnexpectedAdmissionError: Allocate failed due to no healthy "
    "devices present; cannot allocate unhealthy devices gpu.intel.com/i915, which is "
    "unexpected. Restart the pod."
)
ADMISSION_REPLY_NO_NAME = (
    "frigate-0 failed with UnexpectedAdmissionError: Allocate failed due to no healthy "
    "devices. Restart the pod."
)

PAYLOAD = {"alerts": [{
    "status": "firing",
    "labels": {"alertname": "FluxHelmReleaseStalled", "severity": "critical",
               "namespace": "flux-system", "exported_namespace": "home",
               "name": "frigate", "reason": "InstallFailed"},
    "annotations": {"summary": "HelmRelease home/frigate is not Ready for more than 10 minutes."},
    "generatorURL": "",
}]}

NODES = ["master1", "worker2", "worker3", "worker1"]
PLUGIN_PODS = {n: "intel-gpu-plugin-intel-device-plugin-gpu-%s" % n for n in NODES}


def _fq(node):
    return node + ".example.test"


class FakeProm:
    """Instant-query fixture keyed on substrings of the PromQL the bridge sends.

    Defaults reproduce the incident: allocatable 0 on every Intel node (peak 3 over 7d),
    plugin pods Running/Ready with 0 restarts, frigate-0 Pending and requesting one i915.
    Acts as the replacement for bridge._prom_opt (returns None when `down`)."""

    def __init__(self, now=0, peak=3, absent=(), down=False, admission_pod=None):
        self.now, self.peak, self.absent = now, peak, set(absent)
        self.down, self.admission_pod = down, admission_pod
        self.queries = []

    def __call__(self, query):
        self.queries.append(query)
        if self.down:
            return None
        if 'kube_pod_status_phase{phase="Pending"}' in query:
            return [({"namespace": "home", "pod": "frigate-0",
                      "resource": "gpu_intel_com_i915"}, "1")]
        if "kube_pod_status_reason" in query:
            if not self.admission_pod:
                return []
            return [({"namespace": "home", "pod": self.admission_pod}, "1")]
        if "kube_pod_container_resource_requests" in query and "pod=~" in query:
            return [({"resource": "gpu_intel_com_i915"}, "1")]
        if "max_over_time(kube_node_status_allocatable" in query:
            return [({"node": _fq(n)}, str(self.peak)) for n in NODES]
        if "kube_node_status_allocatable" in query:
            return [({"node": _fq(n)}, str(self.now)) for n in NODES if n not in self.absent]
        if "kube_pod_info" in query:
            return [({"namespace": "kube-system", "pod": PLUGIN_PODS[n], "node": _fq(n)}, "1")
                    for n in NODES]
        if "kube_pod_status_ready" in query:
            return [({"namespace": "kube-system", "pod": p}, "1") for p in PLUGIN_PODS.values()]
        if "restarts_total" in query:
            return [({"namespace": "kube-system", "pod": p}, "0") for p in PLUGIN_PODS.values()]
        return []


def run_handle(reply, prom):
    """Drive the real _handle() with a canned agent reply; return (emails, prompt)."""
    sent = []
    bridge._sem.acquire()  # _handle() releases it in its finally
    with mock.patch.object(bridge, "_call_agent", return_value=reply) as agent, \
            mock.patch.object(bridge, "_prom_opt", prom, create=True), \
            mock.patch.object(bridge, "_notify", lambda subj, body: sent.append((subj, body))), \
            mock.patch.object(bridge.time, "sleep"):
        bridge._handle(PAYLOAD)
    return sent, agent.call_args[0][0]


class MissReproduced(unittest.TestCase):
    """The 2026-11-29 miss, end to end through _handle()."""

    def test_miss_is_flagged_and_carries_the_allocatable(self):
        sent, _ = run_handle(MISS_REPLY, FakeProm())
        self.assertEqual(len(sent), 1)
        body = sent[0][1]
        self.assertIn("INCOMPLETE DIAGNOSIS", body)
        self.assertIn("gpu.intel.com/i915", body)
        self.assertIn("allocatable", body)
        # per-node ground truth: 0 now, 3 at the 7d peak, on the node that matches
        self.assertIn("worker1=0 (was 3)", body)
        self.assertIn("not advertising gpu.intel.com/i915", body)
        # the untaint/relabel advice is explicitly walked back
        self.assertIn("Do not relabel or untaint", body)
        # the agent's own text is preserved, not rewritten
        self.assertIn(MISS_REPLY, body)

    def test_flag_comes_before_the_agent_note(self):
        body = run_handle(MISS_REPLY, FakeProm())[0][0][1]
        self.assertLess(body.index("INCOMPLETE DIAGNOSIS"), body.index(MISS_REPLY))

    def test_plugin_pod_health_is_reported_with_the_ready_caveat(self):
        body = run_handle(MISS_REPLY, FakeProm())[0][0][1]
        self.assertIn("worker1", body)
        self.assertIn(PLUGIN_PODS["worker1"], body)
        # Ready is not the same as registered: the incident's plugin pods were Ready.
        self.assertIn("Ready does NOT mean", body)


class PreGather(unittest.TestCase):
    def test_pending_pod_on_degraded_resource_is_in_the_agent_prompt(self):
        _, prompt = run_handle(GOOD_REPLY, FakeProm())
        self.assertIn("Pending pods blocked on an extended resource", prompt)
        self.assertIn("home/frigate-0", prompt)
        self.assertIn("gpu_intel_com_i915", prompt)
        self.assertIn("worker1=0 (was 3)", prompt)

    def test_healthy_resource_adds_nothing_to_the_prompt(self):
        _, prompt = run_handle(GOOD_REPLY, FakeProm(now=3))
        self.assertNotIn("Pending pods blocked on an extended resource", prompt)

    def test_prompt_carries_the_rule(self):
        _, prompt = run_handle(GOOD_REPLY, FakeProm(now=3))
        self.assertIn("Insufficient <vendor.tld/resource>", prompt)
        self.assertIn("allocatable", prompt)
        self.assertIn("device-plugin", prompt)
        self.assertIn("Preempted", prompt)
        self.assertIn("no healthy devices", prompt)
        self.assertIn("Never recommend untainting or relabeling", prompt)


class CompleteDiagnosisPasses(unittest.TestCase):
    def test_reply_that_cites_allocatable_is_unchanged(self):
        sent, _ = run_handle(GOOD_REPLY, FakeProm())
        self.assertEqual(sent[0][1], GOOD_REPLY)

    def test_untaint_advice_is_flagged_even_when_allocatable_is_mentioned(self):
        reply = GOOD_REPLY + " Also untaint the node so the pod can land."
        body = run_handle(reply, FakeProm())[0][0][1]
        self.assertIn("INCOMPLETE DIAGNOSIS", body)
        self.assertIn("untaint", body)
        self.assertIn(reply, body)

    def test_negated_untaint_advice_is_not_flagged(self):
        reply = GOOD_REPLY + " Do not untaint or relabel anything; fix the plugin."
        sent, _ = run_handle(reply, FakeProm())
        self.assertEqual(sent[0][1], reply)

    def test_untaint_advice_with_healthy_allocatable_is_not_flagged(self):
        reply = GOOD_REPLY.replace("allocatable 0 (was 3)", "allocatable 3") + " Untaint it."
        sent, _ = run_handle(reply, FakeProm(now=3))
        self.assertEqual(sent[0][1], reply)


class VerdictMatchesTheData(unittest.TestCase):
    def test_all_nodes_degraded_names_the_plugin_not_labels(self):
        body = run_handle(MISS_REPLY, FakeProm())[0][0][1]
        self.assertIn("ROOT CAUSE", body)
        self.assertIn("not advertising", body)

    def test_series_absent_counts_as_degraded(self):
        body = run_handle(MISS_REPLY, FakeProm(absent=NODES))[0][0][1]
        self.assertIn("worker1=absent (was 3)", body)
        self.assertIn("ROOT CAUSE", body)

    def test_partial_degradation_does_not_claim_a_fleet_wide_root_cause(self):
        prom = FakeProm(now=3, absent=["worker1"])
        body = run_handle(MISS_REPLY, prom)[0][0][1]
        self.assertIn("worker1=absent (was 3)", body)
        self.assertIn("missing or reduced on 1 of 4 nodes", body)
        self.assertNotIn("ROOT CAUSE", body)

    def test_healthy_allocatable_flags_incomplete_but_blames_nothing(self):
        body = run_handle(MISS_REPLY, FakeProm(now=3))[0][0][1]
        self.assertIn("INCOMPLETE DIAGNOSIS", body)
        self.assertIn("not a plugin-registration fault", body)
        self.assertNotIn("ROOT CAUSE", body)


class AdmissionError(unittest.TestCase):
    def test_no_healthy_devices_with_resource_name_is_checked(self):
        body = run_handle(ADMISSION_REPLY, FakeProm())[0][0][1]
        self.assertIn("INCOMPLETE DIAGNOSIS", body)
        self.assertIn("worker1=0 (was 3)", body)

    def test_no_healthy_devices_without_a_name_resolves_it_from_the_failed_pod(self):
        prom = FakeProm(admission_pod="frigate-0")
        body = run_handle(ADMISSION_REPLY_NO_NAME, prom)[0][0][1]
        self.assertIn("INCOMPLETE DIAGNOSIS", body)
        self.assertIn("worker1=0 (was 3)", body)

    def test_no_healthy_devices_unresolvable_still_flags(self):
        body = run_handle(ADMISSION_REPLY_NO_NAME, FakeProm())[0][0][1]
        self.assertIn("INCOMPLETE DIAGNOSIS", body)

    def test_reply_naming_the_device_plugin_is_left_alone(self):
        reply = ADMISSION_REPLY_NO_NAME + " The Intel device plugin is not advertising devices."
        sent, _ = run_handle(reply, FakeProm())
        self.assertEqual(sent[0][1], reply)


class Extraction(unittest.TestCase):
    def test_extended_resources_found(self):
        cases = {
            "1 Insufficient gpu.intel.com/i915, 3 node(s)": ["gpu.intel.com/i915"],
            "Insufficient `nvidia.com/gpu`.": ["nvidia.com/gpu"],
            "2 Insufficient devic.es/coral-usb": ["devic.es/coral-usb"],
            "insufficient gpu.intel.com/i915.": ["gpu.intel.com/i915"],
            "cannot allocate unhealthy devices gpu.intel.com/i915, which is": [
                "gpu.intel.com/i915"],
        }
        for text, want in cases.items():
            self.assertEqual(bridge._extended_resources_in(text), want, text)

    def test_builtin_resources_are_not_extended(self):
        for res in ("cpu", "memory", "ephemeral-storage", "pods"):
            text = "0/11 nodes are available: 4 Insufficient %s." % res
            self.assertEqual(bridge._extended_resources_in(text), [], text)

    def test_prose_with_a_slash_is_not_an_extended_resource(self):
        for text in ("Insufficient cpu/memory on the node", "insufficient permissions/access",
                     "Insufficient memory/swap."):
            self.assertEqual(bridge._extended_resources_in(text), [], text)

    def test_negated_node_shuffle_advice_is_not_advice(self):
        self.assertTrue(bridge._advises_node_shuffle("Next step: untaint the node."))
        self.assertTrue(bridge._advises_node_shuffle("Relabel worker1 and retry."))
        self.assertFalse(bridge._advises_node_shuffle("Do not untaint or relabel anything."))
        self.assertFalse(bridge._advises_node_shuffle("There is no need to relabel the node."))
        self.assertFalse(bridge._advises_node_shuffle("The plugin is the cause."))

    def test_ksm_name_mapping(self):
        self.assertEqual(bridge._ksm_resource("gpu.intel.com/i915"), "gpu_intel_com_i915")
        self.assertEqual(bridge._ksm_resource("nvidia.com/gpu"), "nvidia_com_gpu")
        # idempotent on the already-sanitised form; cannot carry PromQL metacharacters
        self.assertEqual(bridge._ksm_resource("gpu_intel_com_i915"), "gpu_intel_com_i915")
        self.assertEqual(bridge._ksm_resource('x"}) or vector(1) #'), "x____or_vector_1___")


class FailOpen(unittest.TestCase):
    def test_builtin_resource_failure_makes_no_queries_and_changes_nothing(self):
        prom = FakeProm()
        text = "pod Pending: 0/11 nodes are available: 3 Insufficient memory."
        with mock.patch.object(bridge, "_prom_opt", prom, create=True):
            self.assertEqual(bridge._ext_resource_gate(text), text)
        self.assertEqual(prom.queries, [])

    def test_prometheus_down_still_flags_but_without_evidence(self):
        body = run_handle(MISS_REPLY, FakeProm(down=True))[0][0][1]
        self.assertIn("INCOMPLETE DIAGNOSIS", body)
        self.assertIn("could not be read", body)
        self.assertIn(MISS_REPLY, body)

    def test_gate_exception_passes_the_reply_through(self):
        def boom(_q):
            raise RuntimeError("prometheus exploded")
        sent, _ = run_handle(MISS_REPLY, boom)
        self.assertEqual(sent[0][1], MISS_REPLY)

    def test_unrelated_reply_is_untouched(self):
        reply = "KubePodCrashLooping: restarts=4, OOMKilled, raise the limit."
        sent, _ = run_handle(reply, FakeProm())
        self.assertEqual(sent[0][1], reply)


# Regression case: the 2026-11-30 "kagent enrichment: LokiRequestLatency" email. The
# alert fired 03:30-03:34 EST, resolved, and its condition was true again at 03:36 (pending,
# `for:` restarted). The recheck re-evaluated only the expression, saw it true, and sent an
# email whose agent text said the alert was not firing and listed unrelated alerts.
LOKI_EXPR = 'namespace_job_route:loki_request_duration_seconds:99quantile{route!~"(?i).*tail.*"} > 1'
LOKI_LABELS = {
    "alertname": "LokiRequestLatency", "severity": "critical", "namespace": "observability",
    "job": "observability/loki", "route": "loki_api_v1_push",
    # An external label AlertManager carries but the ALERTS series does not.
    "prometheus": "observability/kube-prometheus-stack-prometheus",
}
LOKI_PAYLOAD = {"alerts": [{
    "status": "firing",
    "labels": LOKI_LABELS,
    "annotations": {"message": "observability/loki loki_api_v1_push is experiencing 3.6s "
                               "99th percentile latency."},
    "generatorURL": "http://prometheus.example.test/graph?" + urllib.parse.urlencode(
        {"g0.expr": LOKI_EXPR, "g0.tab": "1"}),
}]}
STALE_REPLY = (
    "VERDICT: NOISE\nLokiRequestLatency is NOT currently firing; ALERTS returns zero firing "
    "series. The notification appears stale. No action needed."
)
REAL_REPLY = (
    "VERDICT: ACTIONABLE\nLokiRequestLatency: push p99 3.6s for 20m on loki_api_v1_push. "
    "Next step: check Ceph write latency on Loki's node."
)


class RecheckProm:
    """bridge._prom_opt replacement for the recheck. `expr_true`: the rule expression still
    returns the alert's series. `state`: the alert's ALERTS state now (firing / pending /
    None for absent). `expr_down` / `alerts_down`: that query fails (None)."""

    def __init__(self, expr_true=True, state="firing", expr_down=False, alerts_down=False):
        self.expr_true, self.state = expr_true, state
        self.expr_down, self.alerts_down = expr_down, alerts_down
        self.queries = []

    def __call__(self, query):
        self.queries.append(query)
        if query.startswith("ALERTS{"):
            if self.alerts_down:
                return None
            if self.state is None or 'alertstate="%s"' % self.state not in query:
                return []
            series = {k: v for k, v in LOKI_LABELS.items() if k != "prometheus"}
            series.update({"__name__": "ALERTS", "alertstate": self.state})
            return [(series, "1")]
        if query == LOKI_EXPR:
            if self.expr_down:
                return None
            if not self.expr_true:
                return []
            base = {"namespace": "observability", "job": "observability/loki"}
            return [(dict(base, route="loki_api_v1_push"), "3.6"),
                    (dict(base, route="/logproto.Pusher/Push"), "3.6")]
        return []


def handle(payload, reply, prom):
    """Drive _handle() with Prometheus 'configured'; return the emails sent."""
    sent = []
    bridge._sem.acquire()  # _handle() releases it in its finally
    with mock.patch.object(bridge, "_call_agent", return_value=reply), \
            mock.patch.object(bridge, "_prom_opt", prom), \
            mock.patch.object(bridge, "PROM_URL", "http://prometheus.example.test"), \
            mock.patch.object(bridge, "_notify", lambda subj, body: sent.append((subj, body))), \
            mock.patch.object(bridge.time, "sleep"):
        bridge._handle(payload)
    return sent


class StillActive(unittest.TestCase):
    """_still_active: expression still true AND ALERTS still firing."""

    def check(self, prom):
        alerts = bridge._firing(LOKI_PAYLOAD)
        with mock.patch.object(bridge, "_prom_opt", prom), \
                mock.patch.object(bridge, "PROM_URL", "http://prometheus.example.test"):
            return bridge._still_active(alerts)

    def test_still_firing_is_active(self):
        self.assertIs(self.check(RecheckProm()), True)

    def test_resolved_then_pending_again_is_not_active(self):
        self.assertIs(self.check(RecheckProm(state="pending")), False)

    def test_expression_cleared_is_not_active_even_while_alerts_lags(self):
        self.assertIs(self.check(RecheckProm(expr_true=False, state="firing")), False)

    def test_expression_query_failure_is_unknown(self):
        self.assertIsNone(self.check(RecheckProm(expr_down=True)))

    def test_alerts_query_failure_fails_open(self):
        self.assertIs(self.check(RecheckProm(alerts_down=True)), True)

    def test_firing_series_for_another_route_does_not_count(self):
        prom = RecheckProm()
        real = prom.__call__

        def other_route(query):
            rows = real(query)
            if query.startswith("ALERTS{") and rows:
                return [(dict(rows[0][0], route="/logproto.Pusher/Push"), "1")]
            return rows
        self.assertIs(self.check(other_route), False)

    def test_no_prometheus_is_unknown(self):
        with mock.patch.object(bridge, "PROM_URL", ""):
            self.assertIsNone(bridge._still_active(bridge._firing(LOKI_PAYLOAD)))


class Verdict(unittest.TestCase):
    """_split_verdict parses the agent's leading VERDICT line."""

    def test_actionable_line_is_stripped(self):
        self.assertEqual(bridge._split_verdict("VERDICT: ACTIONABLE\nDisk full on x."),
                         ("actionable", "Disk full on x."))

    def test_noise(self):
        self.assertEqual(bridge._split_verdict("VERDICT: NOISE\nExpected.")[0], "noise")

    def test_markdown_and_case_are_tolerated(self):
        self.assertEqual(bridge._split_verdict("**Verdict: noise**\nx")[0], "noise")
        self.assertEqual(bridge._split_verdict("`VERDICT: ACTIONABLE`")[0], "actionable")

    def test_missing_line_returns_the_reply_unchanged(self):
        reply = "Disk full on x. VERDICT: NOISE appears later, which does not count."
        self.assertEqual(bridge._split_verdict(reply), (None, reply))

    def test_prompt_asks_for_the_verdict_and_forbids_the_roster(self):
        prompt = bridge._agent_prompt(bridge._firing(LOKI_PAYLOAD))
        for needle in ("VERDICT: ACTIONABLE", "VERDICT: NOISE", "never mention the Watchdog",
                       "never list or explain other firing alerts"):
            self.assertIn(needle, prompt)
        self.assertNotIn("say so briefly", prompt)


class SendGates(unittest.TestCase):
    """Both gates through the real _handle()."""

    def test_loki_regression_resolved_then_pending_sends_nothing(self):
        # Even an ACTIONABLE reply is dropped: the alert is no longer firing.
        self.assertEqual(handle(LOKI_PAYLOAD, REAL_REPLY, RecheckProm(state="pending")), [])

    def test_noise_verdict_on_a_firing_alert_sends_nothing(self):
        self.assertEqual(handle(LOKI_PAYLOAD, STALE_REPLY, RecheckProm()), [])

    def test_actionable_verdict_sends_without_the_verdict_line(self):
        sent = handle(LOKI_PAYLOAD, REAL_REPLY, RecheckProm())
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][0], "kagent enrichment: LokiRequestLatency")
        self.assertTrue(sent[0][1].startswith("LokiRequestLatency: push p99"))
        self.assertNotIn("VERDICT", sent[0][1])

    def test_missing_verdict_fails_open(self):
        reply = "LokiRequestLatency: push p99 3.6s. Next step: check Ceph."
        self.assertEqual(handle(LOKI_PAYLOAD, reply, RecheckProm())[0][1], reply)

    def test_agent_run_failure_sends_nothing(self):
        # 2026-12-12: a context overflow came back as this text and was mailed.
        reply = ("agent run failed: OpenAI chat completion request failed: "
                 "OpenAI API error: 400 Bad Request")
        self.assertEqual(handle(LOKI_PAYLOAD, reply, RecheckProm()), [])
        self.assertEqual(handle(LOKI_PAYLOAD, "\n  Agent Run Failed: timeout", RecheckProm()), [])

    def test_bare_agent_run_failure_sends_nothing(self):
        # 2026-12-30 FluxHelmReleaseStalled: kagent 1.1.x returned the envelope with no
        # detail, and the colon-anchored gate mailed it as the whole enrichment.
        self.assertEqual(handle(LOKI_PAYLOAD, "agent run failed", RecheckProm()), [])
        self.assertEqual(handle(LOKI_PAYLOAD, " Agent run failed.\n", RecheckProm()), [])

    def test_reply_starting_with_the_words_is_still_sent(self):
        reply = "agent run failed to reach Loki earlier; push p99 3.6s. Next step: check Ceph."
        self.assertEqual(len(handle(LOKI_PAYLOAD, reply, RecheckProm())), 1)

    def test_reply_discussing_a_400_is_still_sent(self):
        reply = ("VERDICT: ACTIONABLE\nLokiRequestLatency: pushes fail with 400 Bad Request; "
                 "agent run failed: appears in the client log. Next step: check limits.")
        self.assertEqual(len(handle(LOKI_PAYLOAD, reply, RecheckProm())), 1)

    def test_ext_resource_flag_outranks_a_noise_verdict(self):
        body = run_handle("VERDICT: NOISE\n" + MISS_REPLY, FakeProm())[0][0][1]
        self.assertIn("INCOMPLETE DIAGNOSIS", body)
        self.assertNotIn("VERDICT", body)

    def test_noise_verdict_without_ext_resource_problem_is_suppressed(self):
        self.assertEqual(run_handle("VERDICT: NOISE\nAll benign.", FakeProm())[0], [])


class Cooldown(unittest.TestCase):
    """An alert enriched once is not enriched again within ENRICH_COOLDOWN.
    Week to 2026-12-30: 34 of 53 emails were three Ceph alerts repeating, re-posted by
    AlertManager every 6h while firing or re-fired by a flap. Off for every other case
    (module level, below the import); on here."""

    def setUp(self):
        patcher = mock.patch.object(bridge, "ENRICH_COOLDOWN", 86400)
        patcher.start()
        self.addCleanup(patcher.stop)
        bridge._claimed.clear()

    def test_repost_of_a_firing_alert_sends_once(self):
        self.assertEqual(len(handle(LOKI_PAYLOAD, REAL_REPLY, RecheckProm())), 1)
        self.assertEqual(handle(LOKI_PAYLOAD, REAL_REPLY, RecheckProm()), [])

    def test_repost_does_not_call_the_agent(self):
        handle(LOKI_PAYLOAD, REAL_REPLY, RecheckProm())
        bridge._sem.acquire()
        with mock.patch.object(bridge, "_call_agent") as agent:
            bridge._handle(LOKI_PAYLOAD)
        agent.assert_not_called()

    def test_noise_verdict_also_holds_the_cooldown(self):
        self.assertEqual(handle(LOKI_PAYLOAD, STALE_REPLY, RecheckProm()), [])
        self.assertEqual(handle(LOKI_PAYLOAD, REAL_REPLY, RecheckProm()), [])

    def test_sends_again_after_the_cooldown(self):
        handle(LOKI_PAYLOAD, REAL_REPLY, RecheckProm())
        for fp in bridge._claimed:
            bridge._claimed[fp] -= bridge.ENRICH_COOLDOWN
        self.assertEqual(len(handle(LOKI_PAYLOAD, REAL_REPLY, RecheckProm())), 1)

    def test_zero_disables_it(self):
        with mock.patch.object(bridge, "ENRICH_COOLDOWN", 0):
            handle(LOKI_PAYLOAD, REAL_REPLY, RecheckProm())
            self.assertEqual(
                len(handle(LOKI_PAYLOAD, REAL_REPLY, RecheckProm())), 1)

    def test_only_the_new_alert_in_a_mixed_group_is_enriched(self):
        self.assertEqual(len(bridge._claim([{"fingerprint": "fa"}])), 1)
        got = bridge._claim([{"fingerprint": "fa"}, {"fingerprint": "fb"}])
        self.assertEqual([x["fingerprint"] for x in got], ["fb"])

    def test_alerts_past_the_prompt_cap_are_not_claimed(self):
        payload = {"alerts": [
            {"status": "firing", "labels": {"alertname": "OOMKilled", "pod": "p%d" % i}}
            for i in range(bridge.MAX_ALERTS + 2)]}
        bridge._sem.acquire()
        with mock.patch.object(bridge, "_call_agent", return_value=""):
            bridge._handle(payload)
        self.assertEqual(len(bridge._claimed), bridge.MAX_ALERTS)

    def test_fingerprint_falls_back_to_the_label_set(self):
        fps = [x["fingerprint"] for x in bridge._firing(LOKI_PAYLOAD)]
        self.assertTrue(all(fps))
        self.assertEqual(fps, [x["fingerprint"] for x in bridge._firing(LOKI_PAYLOAD)])


TRANSIENT_REPLY = (
    "VERDICT: TRANSIENT\nLokiRequestLatency: push p99 3.6s since a compactor restart 2m ago. "
    "Next step: if it persists, check Ceph write latency on Loki's node."
)


class FakeTimer:
    """threading.Timer stand-in that records the hold instead of waiting."""
    made = []

    def __init__(self, interval, fn, args):
        self.interval, self.fn, self.args = interval, fn, args
        self.daemon = False
        FakeTimer.made.append(self)

    def start(self):
        pass


class TransientHold(unittest.TestCase):
    """VERDICT: TRANSIENT is held on a timer, re-checked, and sent only if still firing."""

    def setUp(self):
        FakeTimer.made = []
        bridge._transient_pending = 0

    def hold(self, reply, prom, **env):
        with mock.patch.object(bridge.threading, "Timer", FakeTimer), \
                mock.patch.multiple(bridge, **dict({"TRANSIENT_WAIT": 900}, **env)):
            return handle(LOKI_PAYLOAD, reply, prom)

    def follow_up(self, prom):
        sent = []
        t = FakeTimer.made[0]
        with mock.patch.object(bridge, "_prom_opt", prom), \
                mock.patch.object(bridge, "PROM_URL", "http://prometheus.example.test"), \
                mock.patch.object(bridge, "_notify", lambda subj, body: sent.append((subj, body))):
            t.fn(*t.args)
        return sent

    def test_parsed(self):
        self.assertEqual(bridge._split_verdict(TRANSIENT_REPLY)[0], "transient")

    def test_prompt_offers_it(self):
        self.assertIn("VERDICT: TRANSIENT", bridge._agent_prompt(bridge._firing(LOKI_PAYLOAD)))

    def test_held_not_sent_and_worker_slot_released(self):
        self.assertEqual(self.hold(TRANSIENT_REPLY, RecheckProm()), [])
        self.assertEqual(len(FakeTimer.made), 1)
        self.assertEqual(FakeTimer.made[0].interval, bridge.TRANSIENT_WAIT)
        self.assertTrue(FakeTimer.made[0].daemon)
        self.assertEqual(bridge._transient_pending, 1)
        # _handle released its semaphore slot: all MAX_INFLIGHT are free again.
        got = [bridge._sem.acquire(blocking=False) for _ in range(bridge.MAX_INFLIGHT)]
        for ok in got:
            if ok:
                bridge._sem.release()
        self.assertTrue(all(got))

    def test_cleared_during_hold_sends_nothing(self):
        self.hold(TRANSIENT_REPLY, RecheckProm())
        self.assertEqual(self.follow_up(RecheckProm(expr_true=False)), [])
        self.assertEqual(bridge._transient_pending, 0)

    def test_still_firing_after_hold_is_sent_with_a_note(self):
        self.hold(TRANSIENT_REPLY, RecheckProm())
        sent = self.follow_up(RecheckProm())
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][0], "kagent enrichment: LokiRequestLatency")
        self.assertTrue(sent[0][1].startswith("Still firing after 15 min"))
        self.assertIn("compactor restart", sent[0][1])
        self.assertNotIn("VERDICT", sent[0][1])
        self.assertEqual(bridge._transient_pending, 0)

    def test_unknown_after_hold_fails_open(self):
        self.hold(TRANSIENT_REPLY, RecheckProm())
        self.assertEqual(len(self.follow_up(RecheckProm(expr_down=True))), 1)

    def test_cleared_before_the_first_send_is_not_held(self):
        self.assertEqual(self.hold(TRANSIENT_REPLY, RecheckProm(state="pending")), [])
        self.assertEqual(FakeTimer.made, [])

    def test_full_hold_sends_now(self):
        sent = self.hold(TRANSIENT_REPLY, RecheckProm(), MAX_TRANSIENT_PENDING=0)
        self.assertEqual(len(sent), 1)
        self.assertEqual(FakeTimer.made, [])

    def test_zero_wait_sends_now(self):
        sent = self.hold(TRANSIENT_REPLY, RecheckProm(), TRANSIENT_WAIT=0)
        self.assertEqual(len(sent), 1)
        self.assertEqual(FakeTimer.made, [])

    def test_ext_resource_flag_is_not_held(self):
        with mock.patch.object(bridge.threading, "Timer", FakeTimer):
            sent, _ = run_handle("VERDICT: TRANSIENT\n" + MISS_REPLY, FakeProm())
        self.assertIn("INCOMPLETE DIAGNOSIS", sent[0][1])
        self.assertEqual(FakeTimer.made, [])


class AgentInstructions(unittest.TestCase):
    """The observability-operator system prompt must carry the same rule."""

    CR = (pathlib.Path(__file__).resolve().parents[3]
          / "kagent" / "app" / "agent-observability-operator.yaml")

    @unittest.skipUnless(CR.exists(), "agent CR not found relative to this file")
    def test_system_prompt_has_the_extended_resource_rule(self):
        text = self.CR.read_text()
        for needle in ("Insufficient <vendor.tld/resource>", "allocatable",
                       "device-plugin", "Preempted", "no healthy devices",
                       "device plugin not advertising"):
            self.assertTrue(needle in text, "system prompt lacks %r" % needle)



class DatePreamble(unittest.TestCase):
    def test_line_names_the_date(self):
        import datetime
        line = bridge.date_preamble(datetime.datetime(2026, 12, 7, 0, 12))
        self.assertIn("today is Monday 2026-12-07", line)

    def test_agent_message_starts_with_the_date(self):
        import json
        seen = {}

        class R:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self): return b"{}"

        def fake_urlopen(req, timeout=None):
            seen["msg"] = json.loads(req.data)["params"]["arguments"]["message"]
            raise OSError("stop here")

        with mock.patch.object(bridge, "date_preamble", return_value="DATE\n\n"), \
                mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            with self.assertRaises(OSError):
                bridge._call_agent("triage this")
        self.assertEqual(seen["msg"], "DATE\n\ntriage this")


# --- OOM limit-bump gate -------------------------------------------------------------------
# Regression cases: the 2026-12-27 "kagent enrichment: OOMKilled" emails for the health
# PostgREST sidecars. Both proposed 160Mi -> 256Mi. The sidecars climbed ~30Mi/h from start
# after a v16.8 -> v18.0 image bump (v18 sizes its GC nursery per host core), restarting 13
# times. The cache case mirrors the same day's garage-replica job: rclone RSS ~175Mi of a
# 2Gi limit while NFS page cache filled the cgroup. Values below are the live Prometheus
# answers at 2026-12-27 16:30Z (11:30 ET).

HEALTH_REPLY = (
    "VERDICT: ACTIONABLE\nTwo OOMKilled alerts, both real - collab/health-599d5d7c7-9h8cs. "
    "Both postgrest-mk and postgrest-pump were OOMKilled within an hour of each other, each "
    "with 13 restarts. Root cause: the 160Mi memory limit is too tight for postgrest's "
    "workload under current load. Proposed fix: raise the memory limit for postgrest-mk and "
    "postgrest-pump containers in the collab/health Deployment from 160Mi to 256Mi."
)
UNDERSIZED_REPLY = (
    "VERDICT: ACTIONABLE\ncollab/health postgrest-mk was OOMKilled at its 160Mi limit with "
    "RSS at the limit. Next step: bump the memory limit to 256Mi."
)
NEGATED_REPLY = (
    "VERDICT: ACTIONABLE\ncollab/health postgrest-mk climbs steadily after the image bump. "
    "Do not raise the memory limit; roll back the image and compare."
)

V16 = "ghcr.io/postgrest/postgrest:v16.8@sha256:ffef8afee67c1496cf617f21720073295ea5cf88"
V18 = "ghcr.io/postgrest/postgrest:v18.0@sha256:69ce4e101755c94fd8381ba9a1fc69793a1853fb"
MIB = 1048576


def oom_payload(pod="health-599d5d7c7-9h8cs", container="postgrest-mk", ns="collab"):
    return {"alerts": [{
        "status": "firing",
        "labels": {"alertname": "OOMKilled", "severity": "critical", "namespace": ns,
                   "pod": pod, "container": container},
        "annotations": {"description": "Container %s of pod %s in namespace %s OOM-killed"
                                       % (container, pod, ns)},
        "generatorURL": "",
    }]}


class OomProm:
    """Instant-query fixture for _oom_findings, keyed on substrings of the PromQL.
    Defaults are the health sidecar at 16:30Z: limit 160Mi, RSS 158Mi, usage 160Mi,
    median slope 30.1Mi/h, 12 restarts in 24h, v16.8 last seen 12-26 13:09Z, v18.0 live."""

    def __init__(self, limit=160, rss=158, usage=160, slope=30.1, kills=12,
                 images=(V16, V18), live=(V18,), last_old=1798290587.0, down=False):
        self.limit, self.rss, self.usage, self.slope = limit, rss, usage, slope
        self.kills, self.images, self.live = kills, images, live
        self.last_old, self.down = last_old, down
        self.queries = []

    def __call__(self, query):
        self.queries.append(query)
        if self.down:
            return None
        if "kube_pod_container_resource_limits" in query:
            return [({}, str(self.limit * MIB))]
        if "container_memory_rss" in query:
            return [({}, str(self.rss * MIB))]
        if "container_memory_usage_bytes" in query:
            return [({}, str(self.usage * MIB))]
        if "deriv(" in query:
            return [({}, str(self.slope * MIB / 3600))]
        if "increase(kube_pod_container_status_restarts_total" in query:
            return [({}, str(self.kills))]
        if "timestamp(kube_pod_container_info" in query:
            return [({}, str(self.last_old))]
        if "max_over_time(kube_pod_container_info" in query:
            return [({"image_spec": i}, "1") for i in self.images]
        if "kube_pod_container_info" in query:
            return [({"image_spec": i}, "1") for i in self.live]
        return []


def oom_handle(reply, prom, payload=None):
    sent = []
    with mock.patch.object(bridge, "_call_agent", return_value=reply) as agent, \
            mock.patch.object(bridge, "_prom_opt", prom), \
            mock.patch.object(bridge, "PROM_URL", "http://prometheus.example.test"), \
            mock.patch.object(bridge, "_still_active", return_value=True), \
            mock.patch.object(bridge, "_notify", lambda subj, body: sent.append((subj, body))), \
            mock.patch.object(bridge.time, "sleep"):
        bridge._sem.acquire()  # _handle() releases it in its finally
        bridge._handle(payload or oom_payload())
    return sent, agent.call_args[0][0]


class OomHealthMissReproduced(unittest.TestCase):
    def setUp(self):
        self.sent, self.prompt = oom_handle(HEALTH_REPLY, OomProm())
        self.body = self.sent[0][1]

    def test_limit_bump_advice_is_flagged_before_the_agent_note(self):
        self.assertTrue(self.body.startswith("LIMIT BUMP UNLIKELY TO FIX"))
        self.assertIn("--- agent note (unverified) ---\nTwo OOMKilled alerts", self.body)

    def test_flag_carries_the_climb_and_when_the_next_kill_moves_to(self):
        self.assertIn("climbs a steady ~30Mi/h", self.body)
        self.assertIn("restarted 12 times in 24h", self.body)
        self.assertIn("50% bigger limit (240Mi)", self.body)
        self.assertIn("~8h after start", self.body)

    def test_flag_names_the_image_change(self):
        self.assertIn("image changed in the last 7d (postgrest:v16.8 -> postgrest:v18.0, "
                      "last seen 12-26 08:09 EST)", self.body)

    def test_rss_at_the_limit_is_not_called_page_cache(self):
        self.assertNotIn("Page cache", self.body)

    def test_findings_reach_the_agent_prompt_too(self):
        self.assertIn("climbs a steady ~30Mi/h", self.prompt)
        self.assertIn("do not answer it with a bigger limit", self.prompt)


class OomPageCache(unittest.TestCase):
    def test_rss_far_below_a_full_cgroup_is_flagged_as_cache(self):
        prom = OomProm(limit=2048, rss=175, usage=2048, slope=0, kills=1,
                       images=("ghcr.io/rclone/rclone:1.76.1@sha256:62da",),
                       live=("ghcr.io/rclone/rclone:1.76.1@sha256:62da",))
        reply = ("VERDICT: ACTIONABLE\nstorage/garage-replica rclone OOMKilled. Proposed fix: "
                 "bump resources.limits.memory on the garage-replica CronJob by ~50%.")
        body = oom_handle(reply, prom, oom_payload("garage-replica-29972910-kbr4g", "rclone",
                                                   "storage"))[0][0][1]
        self.assertIn("process RSS peaked at 175Mi (9% of the 2048Mi limit)", body)
        self.assertIn("a bigger limit holds more cache", body)
        self.assertNotIn("climbs", body)
        self.assertNotIn("image changed", body)


class OomGatePassesThrough(unittest.TestCase):
    def test_plain_undersizing_is_left_alone(self):
        prom = OomProm(slope=0, images=(V18,))
        self.assertEqual(oom_handle(UNDERSIZED_REPLY, prom)[0][0][1],
                         UNDERSIZED_REPLY.split("\n", 1)[1])

    def test_startup_ramp_that_hits_the_limit_within_an_hour_is_not_a_climb(self):
        prom = OomProm(slope=1200, images=(V18,))
        self.assertNotIn("LIMIT BUMP", oom_handle(UNDERSIZED_REPLY, prom)[0][0][1])

    def test_negated_advice_is_not_flagged(self):
        self.assertNotIn("LIMIT BUMP", oom_handle(NEGATED_REPLY, OomProm())[0][0][1])

    def test_prometheus_down_passes_the_reply_through(self):
        body = oom_handle(HEALTH_REPLY, OomProm(down=True))[0][0][1]
        self.assertEqual(body, HEALTH_REPLY.split("\n", 1)[1])

    def test_gate_exception_passes_the_reply_through(self):
        with mock.patch.object(bridge, "_oom_findings", side_effect=RuntimeError("boom")):
            out = bridge._oom_limit_gate("raise the memory limit to 256Mi",
                                         bridge._firing(oom_payload()))
        self.assertEqual(out, "raise the memory limit to 256Mi")

    def test_non_memory_alert_makes_no_oom_queries(self):
        prom = OomProm()
        with mock.patch.object(bridge, "_prom_opt", prom), \
                mock.patch.object(bridge, "PROM_URL", "http://prometheus.example.test"):
            bridge._oom_limit_gate("raise the memory limit to 256Mi",
                                   bridge._firing(LOKI_PAYLOAD))
        self.assertEqual(prom.queries, [])


class OomExtraction(unittest.TestCase):
    def test_limit_bump_phrasings(self):
        for text in ("raise the memory limit to 256Mi",
                     "bump it by ~50% (inspect resources.limits.memory first)",
                     "increase the container's memory request and limit",
                     "set limits.memory to 3Gi",
                     "move it from 160Mi to 256Mi",
                     "inspect the current resources.limits.memory on the garage-replica "
                     "CronJob, bump it by ~50 %"):
            self.assertTrue(bridge._advises_limit_bump(text), text)

    def test_not_limit_bump_advice(self):
        for text in ("memory usage keeps growing until the limit",
                     "never raise the memory limit for this",
                     "roll back the image"):
            self.assertFalse(bridge._advises_limit_bump(text), text)

    def test_workload_prefix(self):
        for pod, want in (("health-599d5d7c7-9h8cs", "health"),
                          ("garage-replica-29972910-kbr4g", "garage-replica"),
                          ("paperless-0", "paperless"),
                          ("cilium-abcde", "cilium")):
            self.assertEqual(bridge._workload(pod), want)


# Regression case: the 2026-12-27 "kagent enrichment: OllamaWedged" email (13:12 EST).
# worker7 was drained and rebooted, so ollama-0 (pinned to its P40) could not run and every
# probe failed. The reply put VERDICT: TRANSIENT on line 2 behind a preamble, so the parse
# failed open and skipped the hold; the probe recovered ~2 min after the send. The body
# called it a slow model warm-up. Live values: worker7 booted 1798394853 (13:07:33 EST),
# cordoned within the window; ollama-0 created 1798394139 (12:55:39 EST).
OLLAMA_EXPR = 'avg_over_time(probe_success{instance=~"https?://ollama\\\\.ai\\\\.svc.*/api/embed"}[11m]) == 0'
OLLAMA_PAYLOAD = {"alerts": [{
    "status": "firing",
    "labels": {"alertname": "OllamaWedged", "severity": "critical",
               "namespace": "observability", "job": "probe/observability/ollama-embed",
               "instance": "http://ollama.ai.svc.cluster.local:11434/api/embed"},
    "annotations": {"summary": "ollama (P40) synthetic embed probe failing"},
    "generatorURL": "http://prometheus.example.test/graph?" + urllib.parse.urlencode(
        {"g0.expr": OLLAMA_EXPR, "g0.tab": "1"}),
}]}
OLLAMA_REPLY = (
    "OllamaWedged triage — focusing on the listed alert.\n\n"
    "VERDICT: TRANSIENT\n\n"
    "The ollama-0 pod is 15 minutes old, 0 restarts, Ready 1/1. The bge-m3 model is not yet "
    "loaded. The 15-minute age likely means the model is still warming up into VRAM."
)
W7 = "worker7.thesteamedcrab.com"


class MaintProm:
    """Instant-query fixture for _maintenance_findings: the 13:12 EST state by default."""

    def __init__(self, booted=(W7,), cordoned=(W7,), still=(), nodes=(W7,),
                 created=1798394139.0, down=False):
        self.booted, self.cordoned, self.still = booted, cordoned, still
        self.nodes, self.created, self.down = nodes, created, down
        self.queries = []

    def __call__(self, query):
        self.queries.append(query)
        if self.down:
            return None
        if "node_boot_time_seconds" in query:
            return [({"instance": n + ":9100", "nodename": n}, "1798394853") for n in self.booted]
        if "max_over_time(kube_node_spec_unschedulable" in query:
            return [({"node": n}, "1") for n in self.cordoned]
        if "kube_node_spec_unschedulable" in query:
            return [({"node": n}, "1") for n in self.still]
        if "kube_pod_info" in query:
            return [({"node": n}, "1") for n in self.nodes]
        if "kube_pod_created" in query:
            return [({"pod": "ollama-0"}, str(self.created))] if self.created else []
        return []


def maint_handle(reply, prom, payload=None):
    """_handle() with the still-firing recheck true and the hold recorded, not waited."""
    FakeTimer.made = []
    bridge._transient_pending = 0
    sent = []
    with mock.patch.object(bridge, "_call_agent", return_value=reply) as agent, \
            mock.patch.object(bridge, "_prom_opt", prom), \
            mock.patch.object(bridge, "PROM_URL", "http://prometheus.example.test"), \
            mock.patch.object(bridge, "_still_active", return_value=True), \
            mock.patch.object(bridge, "TRANSIENT_WAIT", 900), \
            mock.patch.object(bridge.threading, "Timer", FakeTimer), \
            mock.patch.object(bridge, "_notify", lambda subj, body: sent.append((subj, body))), \
            mock.patch.object(bridge.time, "sleep"):
        bridge._sem.acquire()  # _handle() releases it in its finally
        bridge._handle(payload or OLLAMA_PAYLOAD)
    return sent, agent.call_args[0][0]


class OllamaWedgedMissReproduced(unittest.TestCase):
    def setUp(self):
        self.sent, self.prompt = maint_handle(OLLAMA_REPLY, MaintProm())

    def test_verdict_behind_a_preamble_is_parsed_and_held(self):
        self.assertEqual(self.sent, [])
        self.assertEqual(len(FakeTimer.made), 1)

    def test_held_note_carries_the_maintenance_evidence(self):
        body = FakeTimer.made[0].args[2]
        self.assertTrue(body.startswith("NODE MAINTENANCE (automated check):"))
        self.assertIn("ai/ollama: node worker7 was cordoned (drained) and rebooted at "
                      "12-27 13:07 EST in the last 2h; the pod was recreated at 12-27 12:55 EST",
                      body)
        self.assertIn("--- agent note (unverified) ---\nThe ollama-0 pod", body)
        self.assertNotIn("VERDICT", body)
        self.assertNotIn("focusing on the listed alert", body)

    def test_evidence_reaches_the_agent_prompt(self):
        self.assertIn("node worker7 was cordoned (drained) and rebooted", self.prompt)
        self.assertIn("the outage is node maintenance", self.prompt)

    def test_probe_target_resolves_to_the_service_pods(self):
        self.assertEqual(bridge._maint_targets(bridge._firing(OLLAMA_PAYLOAD)),
                         [("ai", "ollama|ollama-.*", "ai/ollama")])


class MaintenanceHold(unittest.TestCase):
    def test_planned_maintenance_holds_even_an_actionable_verdict(self):
        sent, _ = maint_handle("VERDICT: ACTIONABLE\nollama is wedged, restart it.", MaintProm())
        self.assertEqual(sent, [])
        self.assertEqual(len(FakeTimer.made), 1)

    def test_still_cordoned_is_said(self):
        maint_handle("VERDICT: ACTIONABLE\nx", MaintProm(still=(W7,)))
        self.assertIn("node worker7 is still cordoned", FakeTimer.made[0].args[2])

    def test_reboot_without_cordon_is_sent_now_as_possibly_unplanned(self):
        sent, _ = maint_handle("VERDICT: ACTIONABLE\nollama down.", MaintProm(cordoned=()))
        self.assertEqual(FakeTimer.made, [])
        self.assertIn("rebooted at 12-27 13:07 EST", sent[0][1])
        self.assertIn("may have been unplanned", sent[0][1])

    def test_no_maintenance_leaves_the_reply_alone(self):
        sent, _ = maint_handle("VERDICT: ACTIONABLE\nollama down.",
                               MaintProm(booted=(), cordoned=()))
        self.assertEqual(sent[0][1], "ollama down.")
        self.assertEqual(FakeTimer.made, [])

    def test_maintenance_on_another_node_does_not_count(self):
        sent, _ = maint_handle("VERDICT: ACTIONABLE\nollama down.",
                               MaintProm(booted=("worker2.thesteamedcrab.com",),
                                         cordoned=("worker2.thesteamedcrab.com",)))
        self.assertEqual(sent[0][1], "ollama down.")

    def test_noise_is_still_suppressed(self):
        self.assertEqual(maint_handle("VERDICT: NOISE\nResolved.", MaintProm())[0], [])
        self.assertEqual(FakeTimer.made, [])

    def test_prometheus_down_fails_open(self):
        sent, _ = maint_handle("VERDICT: ACTIONABLE\nollama down.", MaintProm(down=True))
        self.assertEqual(sent[0][1], "ollama down.")

    def test_check_exception_fails_open(self):
        with mock.patch.object(bridge, "_maint_targets", side_effect=RuntimeError("boom")):
            self.assertEqual(bridge._maintenance_findings(bridge._firing(OLLAMA_PAYLOAD)), [])

    def test_pod_label_is_used_when_present(self):
        payload = oom_payload("ollama-0", "main", "ai")
        self.assertEqual(bridge._maint_targets(bridge._firing(payload)),
                         [("ai", "ollama\\-0", "ai/ollama-0")])

    def test_alert_without_a_target_makes_no_queries(self):
        prom = MaintProm()
        with mock.patch.object(bridge, "_prom_opt", prom), \
                mock.patch.object(bridge, "PROM_URL", "http://prometheus.example.test"):
            self.assertEqual(bridge._maintenance_findings(bridge._firing(LOKI_PAYLOAD)), [])
        self.assertEqual(prom.queries, [])


class VerdictPreamble(unittest.TestCase):
    def test_two_preamble_lines_are_tolerated_and_dropped(self):
        self.assertEqual(bridge._split_verdict("Triage.\nScope: one alert.\nVERDICT: NOISE\nx"),
                         ("noise", "x"))

    def test_verdict_deep_in_the_reply_does_not_count(self):
        reply = "a\nb\nc\nVERDICT: NOISE\nx"
        self.assertEqual(bridge._split_verdict(reply), (None, reply))


if __name__ == "__main__":
    os.environ.setdefault("PYTHONHASHSEED", "0")
    unittest.main()
