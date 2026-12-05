"""Tests for infra_verify.py -- run: python3 -m unittest test_infra_verify

Regression body is the false infra-triage PROBLEM of 2026-12-05 (UPS/BMC
metrics claimed absent while every series existed). Prometheus is stubbed.
"""
import os
import unittest

# triage_run reads its required env at import time.
for _k in ("AGENT_URL", "AGENT", "AGENT_NAME", "TITLE", "PROMPT"):
    os.environ.setdefault(_k, "test")

import infra_verify  # noqa: E402
import triage_run  # noqa: E402

FALSE_CLAIM = (
    "PROBLEM: SNMP exporter targets for the UPS units and the storage host's BMC "
    "are `up=1` but zero device-specific metrics are scraped — no UPS "
    "battery/load/runtime or BMC power-supply/fan/temperature metrics in "
    "Prometheus despite all 9 SNMP targets being reachable. Root cause: exporter "
    "`snmp.yaml` profile mismatch, wrong community string, or OID walk returning "
    "empty. Next step: exec into the exporter pod and snmpwalk the device, then "
    "fix the job's `snmp.yaml` mapping."
)


def prom(ups_series=2, bmc_series=237, on_battery=0, low_rt=0, low_cap=0,
         replace=0, high_load=0, fail=False):
    """Stub keyed on the expression text."""
    def q(expr):
        if fail:
            raise OSError("prometheus down")
        if expr.startswith('count({job="%s"})' % infra_verify.BMC_JOB):
            return [bmc_series]
        if expr.startswith("count(max_over_time(upsBasicOutputStatus[6h]) == 3)"):
            return [on_battery]
        if "RunTimeRemaining[6h]) < 60000" in expr:
            return [low_rt]
        if "upsAdvBatteryCapacity[6h]) < 50" in expr:
            return [low_cap]
        if "upsAdvBatteryReplaceIndicator[6h]) == 2" in expr:
            return [replace]
        if "upsAdvOutputLoad[6h]) > 80" in expr:
            return [high_load]
        if expr.startswith("count(ups"):
            return [ups_series] if ups_series else []
        return []
    return q


class MissingMetrics(unittest.TestCase):
    def test_exact_false_claim_dropped(self):
        logs = []
        out = infra_verify.verify(FALSE_CLAIM, log=logs.append, query=prom())
        self.assertTrue(triage_run.is_empty_finding(out), out)
        self.assertTrue(any("dropped 1 claim/fix" in m for m in logs), logs)

    def test_true_claim_kept_when_ups_series_missing(self):
        out = infra_verify.verify(FALSE_CLAIM, query=prom(ups_series=0))
        self.assertEqual(out, FALSE_CLAIM)

    def test_bmc_only_claim_needs_bmc_truth(self):
        body = "PROBLEM: no iDRAC metrics are being scraped for the BMC."
        self.assertEqual(infra_verify.verify(body, query=prom(bmc_series=3)), body)
        self.assertTrue(triage_run.is_empty_finding(
            infra_verify.verify(body, query=prom(bmc_series=237))))

    def test_ups_only_claim_ignores_bmc_state(self):
        body = "PROBLEM: no UPS metrics scraped for the rack units."
        out = infra_verify.verify(body, query=prom(bmc_series=0))
        self.assertTrue(triage_run.is_empty_finding(out))

    def test_following_fix_chunk_dropped_unrelated_kept(self):
        body = (FALSE_CLAIM.split(" Root cause")[0] + "\n\n"
                "Next step: snmpwalk the device.\n\n"
                "- Node worker has a pending reboot and 41 days uptime. "
                "Propose a planned drain and reboot in a window.")
        out = infra_verify.verify(body, query=prom())
        self.assertNotIn("snmpwalk", out)
        self.assertIn("pending reboot", out)

    def test_prometheus_failure_passes_through(self):
        out = infra_verify.verify(FALSE_CLAIM, query=prom(fail=True))
        self.assertEqual(out, FALSE_CLAIM)

    def test_no_prom_url_passes_through(self):
        os.environ.pop("PROM_URL", None)
        self.assertEqual(infra_verify.verify(FALSE_CLAIM), FALSE_CLAIM)

    def test_unrelated_exporter_mention_untouched(self):
        body = "PROBLEM: - The exporter pod restarted 3 times in 24h; propose raising its memory limit."
        self.assertEqual(infra_verify.verify(body, query=prom()), body)


class StateClaims(unittest.TestCase):
    def test_on_battery_false_dropped(self):
        body = "PROBLEM: - The larger rack UPS is on battery. Propose checking the input power."
        self.assertTrue(triage_run.is_empty_finding(
            infra_verify.verify(body, query=prom())))

    def test_on_battery_true_kept(self):
        body = "PROBLEM: - The larger rack UPS is on battery. Propose checking the input power."
        self.assertEqual(infra_verify.verify(body, query=prom(on_battery=1)), body)

    def test_replace_flag_false_dropped_true_kept(self):
        body = "PROBLEM: - The battery replace indicator is set on one UPS. Plan a replacement."
        self.assertTrue(triage_run.is_empty_finding(
            infra_verify.verify(body, query=prom())))
        self.assertEqual(infra_verify.verify(body, query=prom(replace=1)), body)

    def test_high_load_false_dropped_true_kept(self):
        body = "PROBLEM: - UPS load is high on the smaller rack UPS. Move a device."
        self.assertTrue(triage_run.is_empty_finding(
            infra_verify.verify(body, query=prom())))
        self.assertEqual(infra_verify.verify(body, query=prom(high_load=1)), body)

    def test_low_capacity_and_low_runtime(self):
        cap = "PROBLEM: - UPS battery capacity is low. Investigate."
        rt = "PROBLEM: - UPS has low runtime remaining. Investigate."
        self.assertTrue(triage_run.is_empty_finding(infra_verify.verify(cap, query=prom())))
        self.assertTrue(triage_run.is_empty_finding(infra_verify.verify(rt, query=prom())))
        self.assertEqual(infra_verify.verify(cap, query=prom(low_cap=1)), cap)
        self.assertEqual(infra_verify.verify(rt, query=prom(low_rt=1)), rt)

    def test_missing_series_never_disproves_a_state_claim(self):
        body = "PROBLEM: - The larger rack UPS is on battery. Propose checking input power."
        self.assertEqual(infra_verify.verify(body, query=prom(ups_series=0)), body)

    def test_budget_judgment_is_not_a_threshold_claim(self):
        body = ("PROBLEM: - UPS runtime is low against the graceful-shutdown budget "
                "at current load. Plan a battery replacement.")
        self.assertEqual(infra_verify.verify(body, query=prom()), body)

    def test_true_item_kept_next_to_false_item(self):
        body = ("PROBLEM:\n- The larger rack UPS is on battery. Propose checking input power.\n"
                "- The BMC reports a failed power supply. Propose a human check.")
        out = infra_verify.verify(body, query=prom())
        self.assertNotIn("on battery", out)
        self.assertIn("failed power supply", out)


if __name__ == "__main__":
    unittest.main()
