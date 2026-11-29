"""Tests for bridge.py's extended-resource evidence + completeness gate.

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
from unittest import mock

import bridge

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

NODES = ["master1", "worker2", "worker3", "worker4"]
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
        self.assertIn("worker4=0 (was 3)", body)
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
        self.assertIn("worker4", body)
        self.assertIn(PLUGIN_PODS["worker4"], body)
        # Ready is not the same as registered: the incident's plugin pods were Ready.
        self.assertIn("Ready does NOT mean", body)


class PreGather(unittest.TestCase):
    def test_pending_pod_on_degraded_resource_is_in_the_agent_prompt(self):
        _, prompt = run_handle(GOOD_REPLY, FakeProm())
        self.assertIn("Pending pods blocked on an extended resource", prompt)
        self.assertIn("home/frigate-0", prompt)
        self.assertIn("gpu_intel_com_i915", prompt)
        self.assertIn("worker4=0 (was 3)", prompt)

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
        self.assertIn("worker4=absent (was 3)", body)
        self.assertIn("ROOT CAUSE", body)

    def test_partial_degradation_does_not_claim_a_fleet_wide_root_cause(self):
        prom = FakeProm(now=3, absent=["worker4"])
        body = run_handle(MISS_REPLY, prom)[0][0][1]
        self.assertIn("worker4=absent (was 3)", body)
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
        self.assertIn("worker4=0 (was 3)", body)

    def test_no_healthy_devices_without_a_name_resolves_it_from_the_failed_pod(self):
        prom = FakeProm(admission_pod="frigate-0")
        body = run_handle(ADMISSION_REPLY_NO_NAME, prom)[0][0][1]
        self.assertIn("INCOMPLETE DIAGNOSIS", body)
        self.assertIn("worker4=0 (was 3)", body)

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
        self.assertTrue(bridge._advises_node_shuffle("Relabel worker4 and retry."))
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


if __name__ == "__main__":
    os.environ.setdefault("PYTHONHASHSEED", "0")
    unittest.main()
