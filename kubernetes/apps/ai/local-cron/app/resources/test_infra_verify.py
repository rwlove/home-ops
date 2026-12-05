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


# --- sentence-level semantics and units (2026-12-05 validation run) ----------
import datetime  # noqa: E402

TODAY = datetime.date(2026, 12, 5)

# Exact text of the false chunk emailed by the validation run (no addresses).
FALSE_CHUNK = (
    "**Both UPS batteries past replace date (SPOF risk).** SNMP telemetry confirms "
    "`upsAdvBatteryReplaceIndicator=1` on both apc-ups-1500 and apc-ups-3000. "
    "Runtime estimates (~36h / ~32h) and 100% capacity are unverified since "
    "batteries are flagged for replacement and diagnostics last ran 12/02/2026 "
    "with no run-down calibration since. A real outage could yield dramatically "
    "shorter runtime than advertised. **Propose:** schedule UPS battery "
    "replacement for both units during a maintenance window (human-only)."
)


def series_stub(dates=None, runtime=None):
    dates = dates or {"apc-ups-1500": "06/16/2025", "apc-ups-3000": "02/07/2030"}
    runtime = runtime or {"apc-ups-1500": 122800.0, "apc-ups-3000": 107200.0}

    def s(expr):
        if expr == infra_verify.Q_REPLACE_DATE:
            return [({"target": t, "upsAdvBatteryRecommendedReplaceDate": d}, 1.0)
                    for t, d in dates.items()]
        if expr == infra_verify.Q_RUNTIME:
            return [({"target": t}, v) for t, v in runtime.items()]
        raise AssertionError(expr)
    return s


def sverify(body, **kw):
    logs = []
    kw.setdefault("series", series_stub())
    out = infra_verify.verify(body, log=logs.append, query=prom(), today=TODAY, **kw)
    return out, logs


class SentenceSemantics(unittest.TestCase):
    def test_exact_false_chunk_is_corrected(self):
        out, logs = sverify(FALSE_CHUNK)
        self.assertNotIn("ReplaceIndicator=1", out)
        self.assertNotIn("~36h", out)
        self.assertNotIn("Both UPS batteries past replace date", out)
        self.assertIn("only apc-ups-1500 past its recommended battery replace date", out)
        self.assertIn("apc-ups-3000 not (due 2030-02-07)", out)
        self.assertIn("apc-ups-1500 ~20 min", out)
        self.assertIn("apc-ups-3000 ~18 min", out)
        # the rest of the finding survives
        self.assertIn("A real outage could yield", out)
        self.assertIn("Propose:", out)
        self.assertTrue(any("fixed 3 sentence" in m for m in logs), logs)

    def test_true_ups1500_overdue_claim_is_kept(self):
        body = ("PROBLEM:\n- apc-ups-1500 is past its recommended battery replace date "
                "(06/16/2025). Propose planning a battery replacement, human-only.")
        out, _ = sverify(body)
        self.assertEqual(out, body)

    def test_true_both_overdue_claim_kept_when_both_are_past(self):
        body = "PROBLEM: - Both UPS batteries are past their recommended replace date. Propose replacing them."
        series = series_stub(dates={"apc-ups-1500": "06/16/2025", "apc-ups-3000": "01/01/2026"})
        out, _ = sverify(body, series=series)
        self.assertEqual(out, body)

    def test_overdue_claim_false_for_the_only_named_ups_is_dropped(self):
        body = "PROBLEM:\n- apc-ups-3000 is overdue for a battery replace. Propose replacing it."
        out, _ = sverify(body)
        self.assertNotIn("overdue", out)

    def test_future_replace_date_wording_is_kept(self):
        body = "PROBLEM:\n- apc-ups-3000 battery will be past its replace date soon. Propose budgeting."
        out, _ = sverify(body)
        self.assertEqual(out, body)

    def test_indicator_one_with_ok_meaning_is_kept(self):
        body = "PROBLEM:\n- `upsAdvBatteryReplaceIndicator=1` means no replacement needed; but the exporter lags. Propose a check."
        out, _ = sverify(body)
        self.assertEqual(out, body)

    def test_runtime_figure_close_to_live_is_kept(self):
        body = "PROBLEM:\n- apc-ups-1500 runtime is ~20 min at current load. Propose a battery review."
        out, _ = sverify(body)
        self.assertEqual(out, body)

    def test_runtime_against_a_budget_is_never_rewritten(self):
        body = ("PROBLEM:\n- apc-ups-1500 runtime of 3 min is below the graceful-shutdown "
                "budget. Propose a battery replacement.")
        out, _ = sverify(body)
        self.assertEqual(out, body)

    def test_runtime_in_seconds_misread_as_hours_is_replaced(self):
        body = "PROBLEM:\n- apc-ups-3000 runtime is about 30 hours at the current load. Propose a battery review."
        out, _ = sverify(body)
        self.assertNotIn("30 hours", out)
        self.assertIn("[verified runtime:", out)

    def test_no_series_source_keeps_everything(self):
        out = infra_verify.verify(FALSE_CHUNK, query=prom(), today=TODAY)
        self.assertEqual(out, FALSE_CHUNK)

    def test_series_failure_keeps_everything(self):
        def boom(expr):
            raise OSError("down")
        out = infra_verify.verify(FALSE_CHUNK, query=prom(), series=boom, today=TODAY)
        self.assertEqual(out, FALSE_CHUNK)

    def test_unnamed_single_ups_claim_is_kept(self):
        body = "PROBLEM:\n- The larger rack UPS battery is past its replace date. Propose a plan."
        out, _ = sverify(body)
        self.assertEqual(out, body)

    def test_unparsable_date_label_is_kept(self):
        series = series_stub(dates={"apc-ups-1500": "n/a", "apc-ups-3000": "02/07/2030"})
        body = "PROBLEM:\n- apc-ups-1500 is overdue for a battery replace. Propose a plan."
        out, _ = sverify(body, series=series)
        self.assertEqual(out, body)


class SeriesHttpPath(unittest.TestCase):
    def test_series_parses_prometheus_json(self):
        import json
        from unittest import mock
        payload = json.dumps({"status": "success", "data": {"result": [
            {"metric": {"target": "apc-ups-1500"}, "value": [1, "127600"]}]}}).encode()

        class R:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self): return payload

        with mock.patch("urllib.request.urlopen", return_value=R()):
            out = infra_verify._series("http://prom", "x", None)
        self.assertEqual(out, [({"target": "apc-ups-1500"}, 127600.0)])


if __name__ == "__main__":
    unittest.main()
