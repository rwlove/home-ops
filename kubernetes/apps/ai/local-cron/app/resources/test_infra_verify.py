"""Tests for infra_verify.py -- run: python3 -m unittest test_infra_verify

Regression body is the false infra-triage PROBLEM of 2026-12-05 (UPS/BMC
metrics claimed absent while every series existed). Prometheus is stubbed.
"""
import os
import unittest
from unittest import mock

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


def series_stub(dates=None, runtime=None, tests=None, results=None, test_fail=False):
    dates = dates or {"apc-ups-1500": "06/16/2025", "apc-ups-3000": "02/07/2030"}
    runtime = runtime or {"apc-ups-1500": 122800.0, "apc-ups-3000": 107200.0}
    tests = tests or {"apc-ups-1500": "12/02/2026", "apc-ups-3000": "12/02/2026"}
    results = results or {"apc-ups-1500": 1.0, "apc-ups-3000": 1.0}

    def s(expr):
        if expr == infra_verify.Q_REPLACE_DATE:
            return [({"target": t, "upsAdvBatteryRecommendedReplaceDate": d}, 1.0)
                    for t, d in dates.items()]
        if expr == infra_verify.Q_RUNTIME:
            return [({"target": t}, v) for t, v in runtime.items()]
        if expr in (infra_verify.Q_TEST_DATE, infra_verify.Q_TEST_RESULT) and test_fail:
            raise OSError("self-test series down")
        if expr == infra_verify.Q_TEST_DATE:
            return [({"target": t, infra_verify.Q_TEST_DATE: d}, 1.0)
                    for t, d in tests.items()]
        if expr == infra_verify.Q_TEST_RESULT:
            return [({"target": t}, v) for t, v in results.items()]
        raise AssertionError(expr)
    return s


def sverify(body, **kw):
    logs = []
    kw.setdefault("series", series_stub())
    kw.setdefault("today", TODAY)
    out = infra_verify.verify(body, log=logs.append, query=prom(), **kw)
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


# --- self-test claims (2026-12-05/06 runs) -----------------------------------
# Exact leaked text: the 2026-12-06 scheduled run. The node-drift chunk is
# genericized (no hostnames in a public repo); it only has to survive.
SELFTEST_EMAIL = (
    "PROBLEM:\n"
    "- **UPS runtime tight at current load** — `apc-ups-1500` (11% load) estimates "
    "20.5 min runtime; `apc-ups-3000` (32% load) estimates 18.7 min. Both are on-line "
    "(not on battery), but runtime would shrink significantly at higher load, "
    "potentially not covering a graceful shutdown. No action now, but flag for review.\n"
    "\n"
    "- **UPS self-test last run 7+ months ago** — both `apc-ups-1500` and "
    "`apc-ups-3000` last ran diagnostics on 12/02/2026. Recommended interval is 3-6 "
    "months. Proposed fix: schedule and run a new diagnostics test on each UPS during "
    "a maintenance window, verify result=1 (passed).\n"
    "- **OS/kernel drift across 6 nodes** — three kernel versions are running. "
    "Proposed fix: update the out-of-date hosts and reboot in a maintenance window."
)
# Exact text from the 2026-12-05 manual validation run.
SELFTEST_94D = (
    "- **UPS-1500 self-test 94d old:** The last diagnostics self-test was performed "
    "12/02/2026. Propose scheduling a UPS self-test/calibration run within the next "
    "week to verify runtime at current load. Human-only: initiate via the UPS network card."
)
BATTERY_WITH_SELFTEST_AGE = (
    "- **UPS-1500 battery overdue for replacement:** The battery last replaced "
    "11/05/2020 (~7y old), recommended replace date was 06/16/2025 (~9mo overdue), "
    "and last diagnostics was 12/02/2026 (~94d old). Propose a human-only windowed "
    "battery swap with the vendor replacement battery, then run a calibration "
    "self-test to verify runtime."
)
DEC6 = datetime.date(2026, 12, 6)


class SelfTestClaims(unittest.TestCase):
    def test_exact_leaked_email_drops_only_the_selftest_finding(self):
        out, logs = sverify(SELFTEST_EMAIL, today=DEC6)
        self.assertNotIn("7+ months", out)
        self.assertNotIn("schedule and run a new diagnostics test", out)
        self.assertIn("UPS runtime tight at current load", out)
        self.assertIn("OS/kernel drift", out)
        self.assertTrue(any("chunk dropped (self-test age" in m for m in logs), logs)
        self.assertFalse(triage_run.is_empty_finding(out))

    def test_exact_leaked_email_is_empty_when_it_was_the_only_finding(self):
        body = "PROBLEM:\n" + SELFTEST_EMAIL.split("\n\n")[1].split("\n- **OS")[0]
        out, _ = sverify(body, today=DEC6)
        self.assertTrue(triage_run.is_empty_finding(out), out)

    def test_94d_headline_dropped(self):
        out, _ = sverify("PROBLEM:\n" + SELFTEST_94D)
        self.assertNotIn("94d", out)
        self.assertNotIn("calibration run", out)

    def test_age_inside_a_true_battery_finding_is_rewritten_not_dropped(self):
        out, _ = sverify("PROBLEM:\n" + BATTERY_WITH_SELFTEST_AGE)
        self.assertNotIn("94d old", out)
        self.assertIn("[verified: last self-test apc-ups-1500 2026-12-02 (3d ago, passed)]", out)
        self.assertIn("~7y old", out)            # battery age untouched
        self.assertIn("battery overdue for replacement", out)
        self.assertIn("Propose a human-only windowed battery swap", out)

    def test_true_age_claim_is_kept(self):
        body = "PROBLEM:\n- apc-ups-1500 self-test last ran 5 months ago. Propose running one."
        out, _ = sverify(body, series=series_stub(tests={"apc-ups-1500": "07/01/2026",
                                                         "apc-ups-3000": "12/02/2026"}))
        self.assertEqual(out, body)

    def test_age_close_to_live_is_kept(self):
        body = "PROBLEM:\n- Both UPS self-tests ran 2 days ago and passed; runtime is fine. Propose nothing."
        out, _ = sverify(body)
        self.assertEqual(out, body)

    def test_interval_figure_is_not_an_age(self):
        body = "PROBLEM:\n- Recommended UPS self-test interval is 3-6 months; ours is biweekly. Propose nothing."
        out, _ = sverify(body)
        self.assertEqual(out, body)

    def test_stale_claim_without_figure(self):
        body = "PROBLEM:\n- Both UPS self-tests are overdue. Propose running one on each UPS."
        out, _ = sverify(body)
        self.assertTrue(triage_run.is_empty_finding(out), out)
        old = series_stub(tests={"apc-ups-1500": "10/01/2026", "apc-ups-3000": "10/01/2026"})
        out, _ = sverify(body, series=old)
        self.assertEqual(out, body)

    def test_failed_claim(self):
        body = "PROBLEM:\n- apc-ups-3000 self-test failed. Propose a battery check."
        out, _ = sverify(body)
        self.assertTrue(triage_run.is_empty_finding(out), out)
        failed = series_stub(results={"apc-ups-1500": 1.0, "apc-ups-3000": 2.0})
        out, _ = sverify(body, series=failed)
        self.assertEqual(out, body)

    def test_conditional_failure_wording_is_kept(self):
        body = "PROBLEM:\n- apc-ups-1500 battery is old; if the self-test fails, replace it. Propose a plan."
        out, _ = sverify(body)
        self.assertEqual(out, body)

    def test_unparsable_test_date_is_kept(self):
        body = "PROBLEM:\n" + SELFTEST_94D
        out, _ = sverify(body, series=series_stub(tests={"apc-ups-1500": "n/a",
                                                          "apc-ups-3000": "12/02/2026"}))
        self.assertEqual(out, body)

    def test_selftest_series_failure_keeps_other_checks(self):
        out, logs = sverify(FALSE_CHUNK, series=series_stub(test_fail=True))
        self.assertNotIn("ReplaceIndicator=1", out)   # replace-date/indicator checks still run
        self.assertTrue(any("self-test series failed" in m for m in logs), logs)
        out, _ = sverify("PROBLEM:\n" + SELFTEST_94D, series=series_stub(test_fail=True))
        self.assertIn("94d", out)                     # self-test claim not checked -> kept

    def test_fix_chunk_after_dropped_headline_is_dropped(self):
        body = ("PROBLEM:\n- apc-ups-3000 self-test last ran 9 months ago.\n\n"
                "Proposed fix: run a self-test in a window.\n\n"
                "- A node has a pending reboot. Propose a planned drain.")
        out, _ = sverify(body)
        self.assertNotIn("9 months", out)
        self.assertNotIn("run a self-test in a window", out)
        self.assertIn("pending reboot", out)



# Exact text of the 2026-12-07 00:12 ET scheduled run. Its battery finding is
# real (UPS-1500 is past its 06/2025 recommended replace date); the self-test
# date "12/02/2026 (future ...)" was 5 days old.
SKEW_EMAIL = (
    "PROBLEM:\n"
    "- UPS-1500 battery is ~6 years old and 16+ months past its recommended "
    "replacement date (06/16/2025); last replaced 11/05/2020. Both UPSes show "
    "self-test date 12/02/2026 (future \u2014 likely clock skew on NMCs). Proposal: "
    "replace the UPS-1500 battery during a planned maintenance window; the UPS is "
    "online at 11% load with ~20 min runtime, no urgency to act immediately. Verify "
    "UPS-1500 battery health on next self-test cycle."
)
DEC7 = datetime.date(2026, 12, 7)


class SelfTestFutureClaims(unittest.TestCase):
    def test_exact_dec7_email_drops_only_the_skew_sentence(self):
        out, logs = sverify(SKEW_EMAIL, today=DEC7)
        self.assertNotIn("clock skew", out)
        self.assertNotIn("future", out)
        self.assertIn("16+ months past its recommended replacement date", out)
        self.assertIn("replace the UPS-1500 battery", out)
        self.assertIn("next self-test cycle", out)
        self.assertTrue(any("not in the future" in m for m in logs), logs)
        self.assertFalse(triage_run.is_empty_finding(out))

    def test_skew_headline_drops_the_finding(self):
        body = ("PROBLEM:\n- **UPS NMC clock skew** \u2014 apc-ups-3000 self-test date "
                "12/02/2026 is in the future. Propose resyncing NTP on the NMC.\n\n"
                "- A node has a pending reboot. Propose a planned drain.")
        out, _ = sverify(body, today=DEC7)
        self.assertNotIn("clock skew", out)
        self.assertNotIn("resyncing NTP", out)
        self.assertIn("pending reboot", out)

    def test_really_future_date_is_kept(self):
        series = series_stub(tests={"apc-ups-1500": "12/20/2026", "apc-ups-3000": "12/20/2026"})
        out, _ = sverify(SKEW_EMAIL, today=DEC7, series=series)
        self.assertIn("clock skew", out)

    def test_future_date_on_the_named_ups_only_is_kept(self):
        series = series_stub(tests={"apc-ups-1500": "12/02/2026", "apc-ups-3000": "12/20/2026"})
        body = "PROBLEM:\n- apc-ups-3000 self-test date is in the future: NMC clock skew. Propose NTP."
        out, _ = sverify(body, today=DEC7, series=series)
        self.assertIn("clock skew", out)

    def test_proposal_to_test_in_the_future_is_not_a_date_claim(self):
        body = ("PROBLEM:\n- apc-ups-1500 battery is past its recommended replace date. "
                "Propose a battery swap and run another self-test in the future.")
        out, _ = sverify(body, today=DEC7)
        self.assertIn("run another self-test in the future", out)

    def test_conditional_skew_wording_is_kept(self):
        body = ("PROBLEM:\n- apc-ups-1500 battery is past its recommended replace date; "
                "if the self-test date ever shows clock skew, resync NTP. Propose a swap.")
        out, _ = sverify(body, today=DEC7)
        self.assertIn("clock skew", out)



# Exact text of the 2026-12-07 06:39 ET manual run (the first with today's date
# in the prompt): 06/15/2025 -> 12/07/2026 is 540 days, not 603.
OVERDUE_EMAIL = (
    "PROBLEM:\n"
    "- **apc-ups-1500 battery overdue**: last-replace `11/05/2020` (6+ yrs), "
    "recommended-replace `06/15/2025` (603 days past). Replace-indicator=1 (no flag "
    "yet), but runtime at 12% load is only 18.2 min \u2014 degrading with age. SPOF: "
    "if this UPS drops, all fed devices go down. **Propose**: human-only battery "
    "replacement; schedule during low-load window; rollback = swap in correct "
    "Schneider replacement kit."
)
LIVE_DATES = {"apc-ups-1500": "06/15/2025", "apc-ups-3000": "02/07/2030"}


class OverdueFigures(unittest.TestCase):
    def v(self, body, **kw):
        kw.setdefault("series", series_stub(dates=LIVE_DATES))
        return sverify(body, today=DEC7, **kw)

    def test_exact_dec7_email_figure_is_rewritten(self):
        out, logs = self.v(OVERDUE_EMAIL)
        self.assertIn("`06/15/2025` (540 days past)", out)
        self.assertNotIn("603", out)
        self.assertIn("(6+ yrs)", out)  # last-replace age, not an overdue figure
        self.assertIn("18.2 min", out)
        self.assertIn("Schneider replacement kit", out)
        self.assertTrue(any("overdue figure" in m for m in logs), logs)

    def test_close_figure_is_kept(self):
        body = "PROBLEM:\n- apc-ups-1500 battery is 545 days past its recommended replace date. Propose a swap."
        out, _ = self.v(body)
        self.assertIn("545 days past", out)

    def test_month_figures(self):
        body = "PROBLEM:\n- apc-ups-1500 battery is 18 months past its recommended replace date. Propose a swap."
        self.assertIn("18 months past", self.v(body)[0])
        body = "PROBLEM:\n- apc-ups-1500 battery is 9 months past its recommended replace date. Propose a swap."
        out, _ = self.v(body)
        self.assertIn("540 days past", out)
        self.assertNotIn("9 months", out)

    def test_plus_is_a_lower_bound(self):
        body = "PROBLEM:\n- apc-ups-1500 battery is 16+ months past its recommended replacement date. Propose a swap."
        self.assertIn("16+ months past", self.v(body)[0])
        body = "PROBLEM:\n- apc-ups-1500 battery is 2+ years past its recommended replacement date. Propose a swap."
        out, _ = self.v(body)
        self.assertNotIn("2+ years", out)
        self.assertIn("540 days past", out)

    def test_overdue_by_form(self):
        body = "PROBLEM:\n- apc-ups-1500 battery replacement is overdue by 900 days. Propose a swap."
        out, _ = self.v(body)
        self.assertIn("overdue by 540 days", out)

    def test_not_overdue_ups_figure_is_left_to_the_past_claim_check(self):
        # 3000 is due 2030: the "past" claim itself is the false part, and the
        # existing replace-date check drops that sentence.
        body = ("PROBLEM:\n- apc-ups-1500 battery is overdue. apc-ups-3000 battery is "
                "40 days past its recommended replace date. Propose a swap.")
        out, _ = self.v(body)
        self.assertNotIn("apc-ups-3000 battery is", out)
        self.assertIn("apc-ups-1500 battery is overdue", out)

    def test_future_wording_is_not_checked(self):
        body = ("PROBLEM:\n- apc-ups-1500 battery replace date passed; it will be 900 days "
                "past due next year. Propose a swap.")
        self.assertIn("900 days", self.v(body)[0])

    def test_unparsable_date_never_rewrites(self):
        series = series_stub(dates={"apc-ups-1500": "garbage", "apc-ups-3000": "02/07/2030"})
        out, _ = self.v(OVERDUE_EMAIL, series=series)
        self.assertIn("603 days past", out)


NO_BMC_EMAIL = (
    "PROBLEM:\n"
    "- **apc-ups-1500 battery overdue**: recommended-replace `06/15/2025` "
    "(540 days past). Propose: human-only battery replacement.\n"
    "- storage host `security-storage` has no BMC SNMP target (no "
    "psu/fan/temp/temperature metrics found in Prometheus) \u2014 no hardware "
    "telemetry; propose adding BMC export.\n"
)


class NoBmcByDesign(unittest.TestCase):
    """Section 5: security-storage has no BMC; saying so is not a finding."""

    def v(self, body, **kw):
        kw.setdefault("series", series_stub(dates=LIVE_DATES))
        return sverify(body, today=DEC7, **kw)

    def test_dec7_recheck_line_is_dropped_keeping_the_real_finding(self):
        out, logs = self.v(NO_BMC_EMAIL)
        self.assertNotIn("security-storage", out)
        self.assertIn("apc-ups-1500 battery overdue", out)
        self.assertTrue(any("no-bmc-by-design" in l for l in logs), logs)

    def test_dropped_even_when_the_idrac_job_is_down(self):
        # The old path dropped it only because beast's BMC job had series.
        out = infra_verify.verify(NO_BMC_EMAIL, query=prom(bmc_series=0),
                                  series=series_stub(dates=LIVE_DATES), today=DEC7)
        self.assertNotIn("security-storage", out)

    def test_fix_chunk_after_it_goes_too(self):
        body = ("PROBLEM:\n\n- security-storage lacks IPMI, so no out-of-band "
                "telemetry.\n\nNext step: deploy a BMC exporter for it.\n\n"
                "- master1 kernel drift vs peers.")
        out, _ = self.v(body)
        self.assertNotIn("security-storage", out)
        self.assertNotIn("BMC exporter", out)
        self.assertIn("master1 kernel drift", out)

    def test_real_disk_finding_on_the_host_is_kept(self):
        for body in (
                "PROBLEM:\n- security-storage: sdc has 8 reallocated sectors; no BMC to cross-check.",
                "PROBLEM:\n- security-storage disk sdd at 61\u00b0C with no BMC.",
                "PROBLEM:\n- security-storage SMART self-test failed on sdc; no BMC present."):
            out, _ = self.v(body)
            self.assertIn("security-storage", out, body)

    def test_aside_in_another_finding_is_removed_in_place(self):
        body = ("PROBLEM:\n- worker8 kernel at 6.12.0-266 vs 271 on peers. "
                "Also security-storage has no BMC metrics.")
        out, _ = self.v(body)
        self.assertIn("worker8 kernel", out)
        self.assertNotIn("security-storage", out)

    def test_other_hosts_missing_bmc_is_not_this_rule(self):
        for s in ("- beast has no BMC metrics.",
                  "- security-storage NFS export is slow."):
            self.assertFalse(infra_verify.is_no_bmc_by_design(s), s)


class DiskSelfTestIsNotUps(unittest.TestCase):
    """A SMART (disk) self-test failure is never disproved by UPS results."""

    def test_smart_failure_kept_while_every_ups_passed(self):
        for body in ("PROBLEM:\n- worker3 SMART self-test failed on sda.",
                     "PROBLEM:\n- beast drive sdq: short self-test failed, LBA 1234."):
            out, _ = sverify(body)
            self.assertEqual(out, body)

    def test_ups_self_test_claim_still_checked(self):
        out, _ = sverify("PROBLEM:\n- apc-ups-1500 self-test failed.")
        self.assertNotIn("self-test failed", out)


FLEET = ("master1", "master2", "master3", "worker1", "worker2", "worker3",
         "worker4", "worker5", "worker6", "worker7")
NEW, OLD = "6.12.0-292.el10.x86_64", "6.12.0-266.el10.x86_64"
OFF_FLEET = {"beast": "6.12.0-271.el10.x86_64", "brain": "7.0.9-205.fc44.x86_64",
             "security-storage": "4.18.0-500.el8.x86_64", "spark": "7.0.0-1027-nvidia"}


def host_series(release=None, reboot=None, ok=FLEET, fail=False):
    """series_stub plus the section-6 node series (FQDN nodenames, as live)."""
    rel = dict({n: NEW for n in FLEET}, **OFF_FLEET)
    rel.update(release or {})
    rb = {n: 0 for n in FLEET}
    rb.update(reboot or {})
    ups = series_stub(dates=LIVE_DATES)

    def fq(n):
        return {"nodename": n + ".example.com"}

    def s(expr):
        if expr in (infra_verify.Q_REBOOT_OK, infra_verify.Q_REBOOT, infra_verify.Q_UNAME) and fail:
            raise OSError("prometheus down")
        if expr == infra_verify.Q_REBOOT_OK:
            return [(fq(n), 1.0) for n in ok]
        if expr == infra_verify.Q_REBOOT:
            return [(fq(n), float(v)) for n, v in rb.items()]
        if expr == infra_verify.Q_UNAME:
            return [(dict(fq(n), release=r), 1.0) for n, r in rel.items()]
        return ups(expr)
    return s


# The 2026-12-11 email: worker7's versionlocked kernel reported as a pending reboot.
REBOOT_EMAIL = (
    "PROBLEM:\n"
    "- worker7 kernel drift: running 6.12.0-266.el10 while the other nodes run "
    "6.12.0-292.el10, a pending reboot. Propose: drain and reboot worker7 in a "
    "window, human-only.\n"
    "- **apc-ups-1500 battery overdue**: recommended-replace `06/15/2025`. "
    "Propose: human-only battery replacement.\n"
)


class RebootAndKernelDrift(unittest.TestCase):
    """Section 6: node_reboot_required / node_uname_info are the truth."""

    def v(self, body, **kw):
        logs = []
        out = infra_verify.verify(body, log=logs.append, query=prom(),
                                  series=host_series(**kw), today=DEC7)
        return out, logs

    def test_dec11_email_keeps_the_drift_and_drops_the_reboot(self):
        out, logs = self.v(REBOOT_EMAIL, release={"worker7": OLD})
        self.assertNotIn("pending reboot", out)
        self.assertNotIn("drain and reboot", out)
        self.assertIn("worker7 runs kernel %s vs %s" % (OLD, NEW), out)
        self.assertIn("no reboot pending", out)
        self.assertIn("node-gpu-kernel.yaml", out)
        self.assertIn("apc-ups-1500 battery overdue", out)
        self.assertTrue(any("no reboot pending" in l for l in logs), logs)

    def test_reboot_claim_on_an_aligned_node_is_dropped_whole(self):
        out, _ = self.v(REBOOT_EMAIL)
        self.assertNotIn("worker7", out)
        self.assertIn("apc-ups-1500 battery overdue", out)

    def test_a_real_pending_reboot_is_kept(self):
        out, _ = self.v(REBOOT_EMAIL, release={"worker7": OLD}, reboot={"worker7": 1})
        self.assertIn("a pending reboot", out)
        self.assertIn("drain and reboot worker7", out)

    def test_fix_chunk_proposing_the_reboot_goes_too(self):
        body = ("PROBLEM:\n\n- worker2 needs a reboot to pick up the new kernel.\n\n"
                "Next step: drain and reboot worker2 in a window.\n\n"
                "- master1 etcd fsync p99 at 40ms.")
        out, _ = self.v(body)
        self.assertNotIn("worker2", out)
        self.assertIn("master1 etcd fsync", out)

    def test_drift_against_off_fleet_hosts_is_out_of_scope(self):
        for body in ("PROBLEM:\n- beast kernel 6.12.0-271 lags the nodes' 6.12.0-292.",
                     "PROBLEM:\n- OS drift: brain runs Fedora 44, security-storage CentOS 8."):
            out, logs = self.v(body)
            self.assertTrue(triage_run.is_empty_finding(out), (body, out))
            self.assertTrue(any("out of scope" in l for l in logs), logs)

    def test_drift_on_an_aligned_node_is_dropped(self):
        out, _ = self.v("PROBLEM:\n- master1 kernel drift vs peers.")
        self.assertTrue(triage_run.is_empty_finding(out), out)

    def test_real_drift_on_an_unlocked_node_is_kept_verbatim(self):
        body = "PROBLEM:\n- worker3 kernel 6.12.0-266 lags its peers on 6.12.0-292."
        out, _ = self.v(body, release={"worker3": OLD})
        self.assertEqual(out, body)

    def test_real_drift_on_the_locked_node_gets_the_playbook(self):
        out, _ = self.v("PROBLEM:\n- worker7 kernel 6.12.0-266 lags its peers.",
                        release={"worker7": OLD})
        self.assertIn("worker7 kernel 6.12.0-266 lags its peers.", out)
        self.assertIn("node-gpu-kernel.yaml", out)

    def test_unknown_or_unchecked_hosts_are_kept(self):
        for body, kw in (
                ("PROBLEM:\n- worker8 has a pending reboot.", {}),
                ("PROBLEM:\n- worker7 and worker8 need a reboot.", {}),
                ("PROBLEM:\n- worker7 has a pending reboot.", {"ok": ()}),
                ("PROBLEM:\n- beast has a pending reboot.", {}),
                ("PROBLEM:\n- If worker7 needs a reboot, drain it first.", {})):
            out, _ = self.v(body, **kw)
            self.assertEqual(out, body, (body, kw))

    def test_prometheus_failure_passes_the_body_through(self):
        out, _ = self.v(REBOOT_EMAIL, fail=True)
        self.assertEqual(out, REBOOT_EMAIL)


NODES = FLEET + ("spark",)
CONDS = ("Ready", "MemoryPressure", "DiskPressure", "PIDPressure",
         "CperHardwareErrorFatal", "NvmeControllerFault")


def cond_series(held=(), missing=(), fail=False):
    """host_series plus kube_node_status_condition: every condition healthy
    (Ready=true, the rest false) all window, except (node, condition) pairs in
    `held`, which were unhealthy at some point. `missing` drops a node's series."""
    base = host_series()

    def s(expr):
        if expr == infra_verify.Q_NODE_COND:
            if fail:
                raise OSError("prometheus down")
            out = []
            for n in NODES:
                if n in missing:
                    continue
                for c in CONDS:
                    healthy = "true" if c == "Ready" else "false"
                    bad = "false" if c == "Ready" else "true"
                    on = (n, c) in held
                    for st in ("true", "false", "unknown"):
                        if on:
                            v = 1.0 if st in (bad, healthy) else 0.0
                        else:
                            v = 1.0 if st == healthy else 0.0
                        out.append(({"node": n + ".example.com", "condition": c,
                                     "status": st}, v))
            return out
        return base(expr)
    return s


# The 2026-12-12 email (domain replaced): every condition read False, for days.
COND_EMAIL = (
    "PROBLEM:\n"
    "- master1/example.com: MemoryPressure=true — only ~12.6 GiB available, plan "
    "to investigate pod allocations and consider resource limits or node scaling.\n"
    "- master3/example.com: MemoryPressure=true — only ~7.4 GiB available, "
    "investigate pod allocations and consider resource limits or node scaling.\n"
    "- worker2/example.com: CperHardwareErrorFatal=true — plan to check BMC/IPMI "
    "hardware logs for specific CPER events and schedule a hardware diagnostic.\n"
    "- All 5 CentOS nodes (master1-3, worker1-7): NvmeControllerFault=true — plan "
    "to run smartctl diagnostics on each NVMe device to verify controller health "
    "and rule out firmware issues.\n"
)


class NodeConditions(unittest.TestCase):
    """Section 7: kube_node_status_condition is the truth."""

    def v(self, body, **kw):
        logs = []
        out = infra_verify.verify(body, log=logs.append, query=prom(),
                                  series=cond_series(**kw), today=DEC7)
        return out, logs

    def test_dec12_email_is_dropped_whole(self):
        out, logs = self.v(COND_EMAIL)
        self.assertTrue(triage_run.is_empty_finding(out), out)
        self.assertEqual(sum("chunk dropped" in l for l in logs), 4, logs)

    def test_dec12_email_through_the_gate(self):
        from unittest import mock
        with mock.patch.dict(os.environ, {"INFRA_VERIFY": "true", "PROM_URL": "http://p"}), \
                mock.patch.object(infra_verify, "_series",
                                  lambda _u, e, _s: cond_series()(e)), \
                mock.patch.object(infra_verify.cilium_verify, "_query",
                                  lambda _u, e: prom()(e)):
            out = triage_run.gate_body(COND_EMAIL)
        self.assertTrue(triage_run.is_empty_finding(out), out)

    def test_a_condition_that_held_keeps_its_bullet_only(self):
        out, _ = self.v(COND_EMAIL, held={("master3", "MemoryPressure")})
        self.assertIn("master3/example.com: MemoryPressure=true", out)
        self.assertNotIn("master1/", out)
        self.assertNotIn("worker2/", out)
        self.assertNotIn("NvmeControllerFault", out)

    def test_a_range_is_kept_if_any_node_in_it_held(self):
        out, _ = self.v(COND_EMAIL, held={("worker6", "NvmeControllerFault")})
        self.assertIn("NvmeControllerFault=true", out)
        self.assertNotIn("MemoryPressure", out)

    def test_ready_false_disproved_and_held(self):
        body = "PROBLEM:\n- worker4 is NotReady: Ready=False since 05:00."
        out, _ = self.v(body)
        self.assertTrue(triage_run.is_empty_finding(out), out)
        out, _ = self.v(body, held={("worker4", "Ready")})
        self.assertEqual(out, body)

    def test_fix_chunk_after_a_dropped_claim_goes_too(self):
        body = ("PROBLEM:\n\n- worker2: `CperHardwareErrorFatal` is True.\n\n"
                "Next step: check the BMC SEL on worker2.\n\n"
                "- apc-ups-1500 battery overdue.")
        out, _ = self.v(body)
        self.assertNotIn("worker2", out)
        self.assertIn("apc-ups-1500 battery overdue", out)

    def test_later_sentence_dropped_in_place(self):
        body = ("PROBLEM:\n- worker5 disk sdb has 12 reallocated sectors. "
                "worker5 also shows DiskPressure=true.")
        out, _ = self.v(body)
        self.assertIn("12 reallocated sectors", out)
        self.assertNotIn("DiskPressure", out)

    def test_unprovable_claims_are_kept(self):
        for body, kw in (
                ("PROBLEM:\n- MemoryPressure=true on the control plane.", {}),
                ("PROBLEM:\n- worker8: MemoryPressure=true.", {}),
                ("PROBLEM:\n- worker1-9: MemoryPressure=true.", {}),
                ("PROBLEM:\n- worker2: MemoryPressure=true.", {"missing": ("worker2",)}),
                ("PROBLEM:\n- worker2: FrobnicatorFault=true.", {}),
                ("PROBLEM:\n- If worker2 reports MemoryPressure=true, cordon it.", {}),
                ("PROBLEM:\n- worker2: MemoryPressure=true.", {"fail": True})):
            out, _ = self.v(body, **kw)
            self.assertEqual(out, body, (body, kw))

    def test_healthy_statement_is_not_a_claim_against_itself(self):
        body = ("PROBLEM:\n- worker2: MemoryPressure=false; inlet temp 41 C on the "
                "storage host iDRAC.")
        out, _ = self.v(body)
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


# The 2026-12-18 06:26 email (verbatim but for the domain). Every drive had 0
# media errors and no critical warning; the error-log counts were lifetime
# "Invalid Field in Command" entries, flat for a week.
NVME_EMAIL = (
    "PROBLEM:\n"
    "- UPS apc-ups-1500 battery overdue for replacement: recommended replace date "
    "06/28/2025 (538 days past), last replaced 11/05/2020 (~6 years old). Schedule "
    "battery replacement and verify runtime at current 25% load.\n"
    "- Elevated NVMe error logs across hosts: worker3 nvme0 (328), worker1 nvme0 "
    "(50), master1 nvme0 (46), master2 nvme3 (42), worker3 nvme1 (22). Query "
    "nvme_error_log per drive and plan replacements for drives accumulating errors.\n"
)
NVME_HOSTS = ("master1", "master2", "worker1", "worker2", "worker3", "beast")


def nvme_series(growth=None, media=None, crit=None, missing=(), fail=False):
    """smartctl per-host truth: flat counts, 0 media errors, no warning, except
    the {host: value} overrides. `missing` drops a host from the media query."""
    growth, media, crit = growth or {}, media or {}, crit or {}
    port = {"beast": ":9633"}

    def s(expr):
        table = {infra_verify.Q_NVME_GROWTH: growth, infra_verify.Q_NVME_MEDIA: media,
                 infra_verify.Q_NVME_CRIT: crit}.get(expr)
        if table is None:
            return []
        if fail:
            raise OSError("prometheus down")
        return [({"instance": h + ".example.com" + port.get(h, "")}, float(table.get(h, 0)))
                for h in NVME_HOSTS
                if not (expr == infra_verify.Q_NVME_MEDIA and h in missing)]
    return s


class NvmeErrorLog(unittest.TestCase):
    """Section 8: an error-log count is not a drive fault."""

    def v(self, body, **kw):
        logs = []
        out = infra_verify.verify(body, log=logs.append, query=prom(),
                                  series=nvme_series(**kw), today=DEC7)
        return out, logs

    def test_dec18_bullet_is_dropped_keeping_the_ups_finding(self):
        out, logs = self.v(NVME_EMAIL)
        self.assertNotIn("NVMe", out)
        self.assertNotIn("plan replacements", out)
        self.assertIn("apc-ups-1500 battery overdue", out)
        self.assertTrue(any("nvme error-log entries flat" in l for l in logs), logs)

    def test_a_real_signal_on_any_named_host_keeps_it(self):
        for kw in ({"growth": {"worker3": 40}}, {"media": {"master1": 2}},
                   {"crit": {"worker1": 4}}, {"missing": ("master2",)}):
            out, _ = self.v(NVME_EMAIL, **kw)
            self.assertIn("Elevated NVMe error logs", out, kw)

    def test_a_signal_on_an_unnamed_host_does_not(self):
        out, _ = self.v(NVME_EMAIL, media={"worker2": 7})
        self.assertNotIn("NVMe", out)

    def test_no_host_named_means_every_host(self):
        body = "PROBLEM:\n- NVMe error log entries rising across the fleet."
        out, _ = self.v(body)
        self.assertTrue(triage_run.is_empty_finding(out), out)
        out, _ = self.v(body, growth={"beast": 30})
        self.assertEqual(out, body)

    def test_fix_chunk_after_it_goes_too(self):
        body = ("PROBLEM:\n\n- worker3 nvme0 error log has 328 entries.\n\n"
                "Next step: replace the worker3 drive.\n\n"
                "- apc-ups-1500 battery overdue.")
        out, _ = self.v(body)
        self.assertNotIn("worker3", out)
        self.assertIn("apc-ups-1500 battery overdue", out)

    def test_unprovable_or_real_faults_are_kept(self):
        for body, kw in (
                ("PROBLEM:\n- worker3 nvme0: 328 error log entries and 3 media errors.", {}),
                ("PROBLEM:\n- worker3 nvme0 error log shows I/O error on read.", {}),
                ("PROBLEM:\n- worker9 nvme0 error log has 12 entries.", {}),
                ("PROBLEM:\n- worker3 nvme0 error log has 328 entries.", {"fail": True}),
                ("PROBLEM:\n- worker3 sdb has 8 reallocated sectors. Its nvme0 error "
                 "log also has 328 entries.", {})):
            out, _ = self.v(body, **kw)
            self.assertEqual(out, body, (body, kw))


# The 2026-12-18 00:26 email (verbatim). 45C is a normal CPU reading; the
# "approaching 87C" is the model's own framing, not an event.
TEMP_EMAIL = (
    "PROBLEM:\n"
    "- **UPS (1500VA) battery recommended replace date overdue** — UPS recommend "
    "replace date label reads 06/28/2025 (~17 months ago). Next step: replace the "
    "battery if self-test fails.\n"
    "- **Dell storage host CPU1 temp at 45°C (CPU2 at 43°C)** — Both are "
    "within non-critical thresholds but CPU1 is approaching its 87°C "
    "upper-critical mark. Next step: monitor thermal trend over the next few days; "
    "if sustained rise, check cooling (fan operation is nominal from iDrac).\n"
)


class BenignTemperature(unittest.TestCase):
    """Section 9: a normal temperature reading is not actionable."""

    def v(self, body):
        logs = []
        out = infra_verify.verify(body, log=logs.append, query=prom(),
                                  series=series_stub(dates=LIVE_DATES), today=DEC7)
        return out, logs

    def test_dec18_bullet_is_dropped_keeping_the_ups_finding(self):
        out, logs = self.v(TEMP_EMAIL)
        self.assertNotIn("CPU1", out)
        self.assertIn("UPS (1500VA) battery", out)
        self.assertTrue(any("benign-temperature" in l for l in logs), logs)

    def test_fix_chunk_after_it_goes_too(self):
        body = ("PROBLEM:\n\n- worker4 inlet temp 31 C.\n\n"
                "Next step: check the rack fans.\n\n- apc-ups-1500 battery overdue.")
        out, _ = self.v(body)
        self.assertNotIn("worker4", out)
        self.assertNotIn("rack fans", out)
        self.assertIn("apc-ups-1500 battery overdue", out)

    def test_hot_faulted_or_changing_readings_are_kept(self):
        for body in (
                "PROBLEM:\n- worker2 CPU temp 91°C 1h peak (critical 100°C).",
                "PROBLEM:\n- beast CPU1 temp 55C and throttling.",
                "PROBLEM:\n- beast CPU1 temp 52C exceeds its 50C warning threshold.",
                "PROBLEM:\n- beast inlet temp 35C, fan 3 failed.",
                "PROBLEM:\n- worker3 temp 45C, up 20C in the last hour.",
                "PROBLEM:\n- security-storage disk sdd at 61°C with no BMC.",
                "PROBLEM:\n- worker5 disk sdb has 12 reallocated sectors; temp 38 C."):
            out, _ = self.v(body)
            self.assertEqual(out, body, body)

    def test_only_a_threshold_figure_is_not_a_reading(self):
        body = "PROBLEM:\n- beast CPU temp approaching its 87C critical mark."
        out, _ = self.v(body)
        self.assertEqual(out, body)


class Dec18ThroughTheGate(unittest.TestCase):

    def test_both_emails_keep_only_the_ups_finding(self):
        from unittest import mock

        def s(e):
            return nvme_series()(e) or series_stub(dates=LIVE_DATES)(e)
        with mock.patch.dict(os.environ, {"INFRA_VERIFY": "true", "PROM_URL": "http://p"}), \
                mock.patch.object(infra_verify, "_series", lambda _u, e, _s: s(e)), \
                mock.patch.object(infra_verify.cilium_verify, "_query",
                                  lambda _u, e: prom()(e)):
            for body, gone in ((NVME_EMAIL, "NVMe"), (TEMP_EMAIL, "CPU1")):
                out = triage_run.gate_body(body)
                self.assertNotIn(gone, out)
                self.assertIn("UPS", out)


class NvmeHostMissingFromGrowth(unittest.TestCase):

    def test_fleet_claim_kept_when_a_host_has_no_growth_series(self):
        base = nvme_series()

        def s(e):
            out = base(e)
            if e == infra_verify.Q_NVME_GROWTH:
                out = [r for r in out if not r[0]["instance"].startswith("beast")]
            return out
        body = "PROBLEM:\n- NVMe error log entries rising across the fleet."
        out = infra_verify.verify(body, query=prom(), series=s, today=DEC7)
        self.assertEqual(out, body)


# --- 2026-12-20: iDRAC enum, battery age, healthy-UPS findings -----------------
DEC20 = datetime.date(2026, 12, 20)
BMC_ROLLUPS = (
    "globalStorageStatus", "globalSystemStatus", "physicalDiskComponentStatus",
    "powerSupplyStatus", "processorDeviceStatus", "systemBIOSStatus",
    "systemStateAmperageStatusCombined", "systemStateBatteryStatusCombined",
    "systemStateChassisIntrusionStatusCombined", "systemStateChassisStatus",
    "systemStateCoolingDeviceStatusCombined", "systemStateCoolingUnitStatusCombined",
    "systemStateCoolingUnitStatusRedundancy", "systemStateGlobalSystemStatus",
    "systemStatePowerSupplyStatusCombined", "systemStatePowerUnitStatusCombined",
    "systemStatePowerUnitStatusRedundancy", "systemStateProcessorDeviceStatusCombined",
    "systemStateTemperatureStatusCombined", "systemStateVoltageStatusCombined")


def dec20_series(bmc=None, bmc_fail=False, status=None, indicator=None,
                 runtime=None, load=None, calibration=None, capacity=None,
                 alerts=(), dates=None, replaced=None, tests=None, results=None):
    """Live values read 2026-12-20, overridable per test."""
    bmc = dict({c: 3.0 for c in BMC_ROLLUPS}, **(bmc or {}))
    base = series_stub(
        dates=dates or {"apc-ups-1500": "06/28/2025", "apc-ups-3000": "02/04/2030"},
        runtime=runtime or {"apc-ups-1500": 41000.0, "apc-ups-3000": 128500.0},
        tests=tests or {"apc-ups-1500": "12/16/2026", "apc-ups-3000": "12/16/2026"},
        results=results)
    status = dict({"apc-ups-1500": 2.0, "apc-ups-3000": 2.0}, **(status or {}))
    indicator = dict({"apc-ups-1500": 1.0, "apc-ups-3000": 1.0}, **(indicator or {}))
    load = dict({"apc-ups-1500": 25.0, "apc-ups-3000": 29.0}, **(load or {}))
    replaced = replaced or {"apc-ups-1500": "11/05/2020", "apc-ups-3000": "06/04/2025"}
    capacity = dict({"apc-ups-1500": 99.0, "apc-ups-3000": 100.0}, **(capacity or {}))
    calibration = dict({"apc-ups-1500": 2.0, "apc-ups-3000": 2.0}, **(calibration or {}))

    def s(expr):
        if expr in (infra_verify.Q_BMC_MAX, infra_verify.Q_BMC_MIN):
            if bmc_fail:
                raise OSError("prometheus down")
            return [({"component": c}, v) for c, v in bmc.items()]
        if expr == infra_verify.Q_UPS_INDICATOR:
            return [({"target": t}, v) for t, v in indicator.items()]
        if expr == infra_verify.Q_UPS_STATUS_MAX:
            return [({"target": t}, v) for t, v in status.items()]
        if expr == infra_verify.Q_UPS_LOAD_MAX:
            return [({"target": t}, v) for t, v in load.items()]
        if expr == infra_verify.Q_UPS_LAST_REPLACE:
            return [({"target": t, infra_verify.Q_UPS_LAST_REPLACE: d}, 1.0)
                    for t, d in replaced.items()]
        if expr == infra_verify.Q_UPS_CALIBRATION:
            return [({"target": t}, v) for t, v in calibration.items()]
        if expr == infra_verify.Q_UPS_CAPACITY:
            return [({"target": t}, v) for t, v in capacity.items()]
        if expr == infra_verify.Q_UPS_ALERTS:
            return [({"alertname": a, "target": t} if t else {"alertname": a}, 1.0)
                    for a, t in alerts]
        return base(expr)
    return s


UPS1500_BULLET = (
    "- **Smaller rack UPS battery past due**: Battery replace flag is 1 (no action "
    "needed by firmware), but the recommended replace date label reads 06/28/2025 "
    "and last replace was 11/05/2020 — that's ~6 years old, well beyond the "
    "typical 3-5 year lifespan. Runtime at current 28% load is only ~7 minutes "
    "(41100 / 6000). Next step: propose a battery replacement.")
DEC20_EMAIL_A = (
    "PROBLEM:\n\n" + UPS1500_BULLET + "\n\n"
    "- **Larger rack UPS battery aging**: Battery replace flag is 1, recommended "
    "replace date is 02/05/2030, but last replace was 06/04/2025 — ~6.5 years "
    "old. Runtime at current 32% load is ~19 minutes (113100 / 6000). This is "
    "within spec per the replace date but aging; propose monitoring and flag for "
    "replacement when the date arrives.\n\n"
    "- **Storage host BMC: critical component status**: globalSystemStatus reports "
    "3 (critical), systemStatePowerSupplyStatusDetails is 0x0303, "
    "systemStatePowerSupplyStatusCombined is 3, and systemStatePowerUnitStatusCombined "
    "is 3 — multiple power/critical alerts. Both PSUs report sensor state 1 (ok) "
    "and show 120V input, but status is 3 (critical/warning in Dell OpenManage). "
    "Both PSUs also report 11000W output against 12320W rated — likely valid at "
    "current ~308W draw. Next step: human checks iDRAC web interface to read the "
    "detailed fault log and confirm whether these are real hardware warnings or a "
    "known iDRAC reporting artifact.")
UPS1500_LINE = (
    "- Small 1500VA UPS battery replacement overdue 539 days (label 06/28/2025 vs "
    "today 12/20/2026) — human-only: replace battery")
DEC20_EMAIL_C = (
    "PROBLEM:\n\n" + UPS1500_LINE + "\n\n"
    "- Large 3000VA UPS runtime ~21 min (124,900 ticks ÷ 6000) — adequate "
    "buffer only if load drops\n\n"
    "- Dell storage host iDRAC: all combined status=3 (power supply, cooling, "
    "global) while individual sensor states=1 and temps 28–46°C nominal "
    "— human-only: verify iDRAC redundancy state at console to confirm whether "
    "both PSUs feed separate UPS circuits")
DEC20_EMAIL_B = (
    "PROBLEM:\n\n- UPS 1500VA battery (<internal-ip>): last replaced 11/05/2020, "
    "~6.1 years old, past the 3–5 year replacement interval. Propose: human-only "
    "in-place battery cartridge swap during a scheduled window — no planned "
    "outage, unit stays online during swap.")


def v20(body, **kw):
    logs = []
    out = infra_verify.verify(body, log=logs.append, query=prom(),
                              series=dec20_series(**kw), today=DEC20)
    return out, logs


class Dec20Emails(unittest.TestCase):
    def test_email_a_keeps_only_the_ups1500_finding(self):
        out, logs = v20(DEC20_EMAIL_A)
        self.assertIn("Smaller rack UPS battery past due", out)
        self.assertIn("~6 years old", out)  # true age, untouched
        self.assertNotIn("Larger rack UPS", out)
        self.assertNotIn("globalSystemStatus", out)
        self.assertTrue(any("bmc-status-ok" in l for l in logs), logs)
        self.assertTrue(any("ups-healthy" in l for l in logs), logs)

    def test_email_c_keeps_only_the_ups1500_finding(self):
        out, _ = v20(DEC20_EMAIL_C)
        self.assertIn(UPS1500_LINE, out)
        self.assertNotIn("3000VA", out)
        self.assertNotIn("iDRAC", out)

    def test_email_b_is_untouched(self):
        out, _ = v20(DEC20_EMAIL_B)
        self.assertEqual(out, DEC20_EMAIL_B)


class BmcStatusClaims(unittest.TestCase):
    """Section 10: ObjectStatusEnum 3 is ok, RedundancyStatusEnum 3 is full."""

    BODY = "PROBLEM:\n\n- beast iDRAC: globalSystemStatus=3 critical, PSU redundancy suspect."

    def test_dropped_when_every_rollup_reads_ok(self):
        out, _ = v20(self.BODY)
        self.assertTrue(triage_run.is_empty_finding(out), out)

    def test_fix_chunk_after_it_goes_too(self):
        out, _ = v20(self.BODY + "\n\nNext step: open the iDRAC web UI.\n\n" + UPS1500_LINE)
        self.assertNotIn("web UI", out)
        self.assertIn(UPS1500_LINE, out)

    def test_kept_when_any_rollup_is_not_ok(self):
        for bad in ({"powerSupplyStatus": 4.0}, {"systemStatePowerUnitStatusRedundancy": 5.0},
                    {"globalSystemStatus": 2.0}):
            out, _ = v20(self.BODY, bmc=bad)
            self.assertEqual(out, self.BODY, bad)

    def test_kept_when_rollups_missing_or_query_fails(self):
        few = {c: 3.0 for c in BMC_ROLLUPS[:5]}
        s = dec20_series()

        def sparse(e):
            if e in (infra_verify.Q_BMC_MAX, infra_verify.Q_BMC_MIN):
                return [({"component": c}, v) for c, v in few.items()]
            return s(e)
        out = infra_verify.verify(self.BODY, query=prom(), series=sparse, today=DEC20)
        self.assertEqual(out, self.BODY)
        out, _ = v20(self.BODY, bmc_fail=True)
        self.assertEqual(out, self.BODY)

    def test_kept_when_it_names_what_rollups_dont_cover(self):
        for body in (
                "PROBLEM:\n- beast iDRAC critical: SEL shows a PCIe AER event on slot 3.",
                "PROBLEM:\n- beast iDRAC warning: disk 2 predictive failure.",
                "PROBLEM:\n- beast PSU 2 failed: input lost since 04:10.",
                "PROBLEM:\n- beast iDRAC warning: firmware 7.00 has a known PSU bug."):
            out, _ = v20(body)
            self.assertEqual(out, body, body)

    def test_ok_wording_without_fault_word_is_not_a_claim(self):
        body = "PROBLEM:\n- beast iDRAC: both PSUs present, 308 W draw."
        out, _ = v20(body)
        self.assertEqual(out, body)


class BatteryAgeFigures(unittest.TestCase):
    """Section 11: "N years old" against the cited last-replace date."""

    CTX = {"today": DEC20}

    def test_wrong_age_rewritten(self):
        sent = "Larger UPS: last replace was 06/04/2025 — ~6.5 years old."
        new, why = infra_verify._battery_age_fix(sent, self.CTX)
        self.assertIn("1.5 years old", new)
        self.assertNotIn("6.5", new)
        self.assertTrue(why)

    def test_true_age_kept(self):
        for sent in ("last replace was 11/05/2020 — that's ~6 years old.",
                     "last replaced 11/05/2020, ~6.1 years old, past the interval.",
                     "replaced 06/04/2025, 18 months old."):
            self.assertEqual(infra_verify._battery_age_fix(sent, self.CTX), (sent, None), sent)

    def test_recommended_date_is_never_used(self):
        sent = "recommended replace date 06/28/2025; battery ~6 years old."
        self.assertEqual(infra_verify._battery_age_fix(sent, self.CTX), (sent, None))

    def test_rewritten_through_verify_when_chunk_survives(self):
        body = ("PROBLEM:\n- Both UPSes: apc-ups-3000 last replace was 06/04/2025 "
                "— ~6.5 years old; apc-ups-1500 needs a new battery.")
        out, logs = v20(body)
        self.assertIn("1.5 years old", out)
        self.assertIn("apc-ups-1500 needs a new battery", out)


class HealthyUps(unittest.TestCase):
    """Section 12: a finding about one UPS that is healthy on every signal."""

    BODY = "PROBLEM:\n\n- UPS 3000 runtime ~21 min — adequate buffer only if load drops."

    def test_dropped_when_healthy(self):
        out, _ = v20(self.BODY)
        self.assertTrue(triage_run.is_empty_finding(out), out)

    def test_kept_when_any_signal_is_unhealthy(self):
        body = "PROBLEM:\n\n- UPS 3000 battery aging; propose monitoring."
        for kw in ({"status": {"apc-ups-3000": 3.0}},
                   {"indicator": {"apc-ups-3000": 2.0}},
                   {"runtime": {"apc-ups-1500": 41000.0, "apc-ups-3000": 50000.0}},
                   {"load": {"apc-ups-3000": 85.0}}):
            out, _ = v20(body, **kw)
            self.assertEqual(out, body, kw)
            self.assertTrue(triage_run.is_empty_finding(v20(body)[0]))

    def test_unhealthy_ups1500_always_kept(self):
        body = "PROBLEM:\n\n- UPS 1500 runtime ~7 min at 25% load."
        out, _ = v20(body)
        self.assertEqual(out, body)

    def test_kept_when_it_names_a_real_condition_or_both_units(self):
        for body in (
                "PROBLEM:\n- UPS 3000 NMC firmware is two releases behind.",
                "PROBLEM:\n- UPS 3000 is a single point of failure for the whole rack.",
                "PROBLEM:\n- UPS 3000 runtime ~21 min, UPS 1500 ~7 min.",
                "PROBLEM:\n- UPS 3000 feeds worker4, which is NotReady."):
            out, _ = v20(body)
            self.assertEqual(out, body, body)

    def test_never_run_calibration_on_healthy_ups_dropped(self):
        # Both rack UPSes read upsAdvTestCalibrationResults 2 (2026-12-20):
        # calibration never run, which is the policy, not a fault.
        for body in ("PROBLEM:\n- UPS 3000 runtime calibration has never been run.",
                     "PROBLEM:\n- UPS 3000 calibration result is 2 (invalid); "
                     "propose running a runtime calibration."):
            out, logs = v20(body)
            self.assertTrue(triage_run.is_empty_finding(out), out)
            self.assertTrue(any("calibration result 2" in m for m in logs), logs)

    def test_calibration_kept_when_in_progress_or_unread(self):
        body = "PROBLEM:\n- UPS 3000 runtime calibration has never been run."
        out, _ = v20(body, calibration={"apc-ups-3000": 3.0})
        self.assertEqual(out, body)
        out, _ = v20(body, calibration={"apc-ups-3000": None})
        self.assertEqual(out, body)

    def test_unidentified_ups_kept(self):
        body = "PROBLEM:\n- The rack UPS runtime is ~21 min."
        out, _ = v20(body)
        self.assertEqual(out, body)

    def test_kept_when_extra_series_missing(self):
        out = infra_verify.verify(self.BODY, query=prom(),
                                  series=series_stub(), today=DEC20)
        self.assertEqual(out, self.BODY)


# --- 2026-12-21: healthy UPS-1500 after its 12/20 battery swap ------------------
DEC21 = datetime.date(2026, 12, 21)
# Live values read 2026-12-21: the 1500 got a new pack on 12/20 (replace date
# and last self-test reset to that day, runtime ~57 min), both UPSes online,
# indicator 1, no UPS alert.
NEW_PACK = dict(
    dates={"apc-ups-1500": "06/20/2031", "apc-ups-3000": "02/04/2030"},
    replaced={"apc-ups-1500": "12/20/2026", "apc-ups-3000": "06/04/2025"},
    tests={"apc-ups-1500": "12/20/2026", "apc-ups-3000": "12/16/2026"},
    runtime={"apc-ups-1500": 340000.0, "apc-ups-3000": 131000.0},
    load={"apc-ups-1500": 31.0, "apc-ups-3000": 34.0})


def v21(body, **kw):
    logs = []
    args = dict(NEW_PACK, **kw)
    out = infra_verify.verify(body, log=logs.append, query=prom(),
                              series=dec20_series(**args), today=DEC21)
    return out, logs


class HealthyUps1500AfterSwap(unittest.TestCase):
    """The 2026-12-21 06:05 run mailed a UPS-1500 "battery" finding while both
    UPSes were healthy; the equivalent UPS-3000 chunk was dropped."""

    HEALTHY_1500 = (
        "UPS-1500 battery: capacity 99%, ~56.7 min runtime at 25% load, "
        "upsAdvBatteryReplaceIndicator 1, self-test passed.",
        "Smaller rack UPS battery at 99% charge, runtime 56.7 min; confirm the new "
        "pack is healthy.",
        "The new battery in the 1500VA unit has only 99% charge.",
        "UPS battery runtime on apc-ups-1500 is 56.7 min, up from ~20 min.",
        "Smaller rack UPS battery: last replace 11/05/2020 per notes, runtime "
        "56.7 min; verify it.",
    )

    def test_healthy_1500_chunk_is_dropped_however_it_is_named(self):
        for line in self.HEALTHY_1500:
            out, logs = v21("PROBLEM:\n- " + line)
            self.assertTrue(triage_run.is_empty_finding(out), line)
            self.assertTrue(any("ups-healthy" in l for l in logs), (line, logs))

    def test_fix_chunk_goes_with_it(self):
        body = ("PROBLEM:\n\n- UPS-1500 battery capacity 99%, runtime 56.7 min.\n\n"
                "- Next step: schedule a runtime calibration.")
        out, _ = v21(body)
        self.assertTrue(triage_run.is_empty_finding(out), out)

    def test_3000_chunk_still_dropped(self):
        out, _ = v21("PROBLEM:\n- UPS 3000 runtime ~21.9 min at 34% load.")
        self.assertTrue(triage_run.is_empty_finding(out), out)

    def test_chunk_naming_both_dropped_only_when_both_healthy(self):
        body = ("PROBLEM:\n- UPS 1500 capacity 99% and UPS 3000 capacity 100%; "
                "both on float, monitor.")
        self.assertTrue(triage_run.is_empty_finding(v21(body)[0]))
        out, _ = v21(body, indicator={"apc-ups-3000": 2.0})
        self.assertEqual(out, body)

    def test_unhealthy_1500_kept_on_every_signal(self):
        line = "PROBLEM:\n- UPS-1500 battery capacity is 99%; monitor the new pack."
        for kw in ({"indicator": {"apc-ups-1500": 2.0}},          # replace flag
                   {"results": {"apc-ups-1500": 2.0, "apc-ups-3000": 1.0}},  # failed self-test
                   {"status": {"apc-ups-1500": 3.0}},             # on battery in window
                   {"capacity": {"apc-ups-1500": 86.0}},          # still charging
                   {"alerts": [("UPSBatteryReplace", "apc-ups-1500")]},
                   {"alerts": [("SnmpExporterApcUpsTargetDown", None)]},
                   {"load": {"apc-ups-1500": 85.0}},
                   {"runtime": {"apc-ups-1500": 41000.0, "apc-ups-3000": 131000.0}},
                   {"tests": {"apc-ups-1500": "11/01/2026", "apc-ups-3000": "12/16/2026"}}):
            out, _ = v21(line, **kw)
            self.assertEqual(out, line, kw)
            out, _ = v21("PROBLEM:\n- Smaller rack UPS battery at 99% charge.", **kw)
            self.assertIn("Smaller rack UPS", out, kw)

    def test_other_ups_alert_does_not_keep_a_healthy_unit(self):
        out, _ = v21("PROBLEM:\n- UPS-1500 battery capacity 99%, runtime 56.7 min.",
                     alerts=[("UPSBatteryReplace", "apc-ups-3000")])
        self.assertTrue(triage_run.is_empty_finding(out), out)

    def test_kept_when_capacity_or_alert_series_unavailable(self):
        body = "PROBLEM:\n- UPS-1500 battery capacity 99%."
        for gone in (infra_verify.Q_UPS_CAPACITY, infra_verify.Q_UPS_ALERTS):
            good = dec20_series(**NEW_PACK)

            def s(expr, good=good, gone=gone):
                if expr == gone:
                    raise OSError("down")
                return good(expr)
            out = infra_verify.verify(body, query=prom(), series=s, today=DEC21)
            self.assertEqual(out, body, gone)
        s = dec20_series(**NEW_PACK)
        out = infra_verify.verify(
            body, query=prom(), today=DEC21,
            series=lambda e: [] if e == infra_verify.Q_UPS_CAPACITY else s(e))
        self.assertEqual(out, body)

    def test_real_conditions_still_kept(self):
        for body in ("PROBLEM:\n- UPS-1500 NMC firmware is two releases behind.",
                     "PROBLEM:\n- UPS-1500 feeds worker4, which is NotReady."):
            self.assertEqual(v21(body)[0], body)


class RecheckVerdict(unittest.TestCase):
    """Section 13: battery-due findings are re-checked from Prometheus."""

    def v(self, text, **kw):
        with mock.patch.dict(os.environ, {"PROM_URL": "http://p"}):
            return infra_verify.recheck_verdict(text, series=dec20_series(**kw), today=DEC20)

    def test_overdue_ups1500_is_present(self):
        for text in (UPS1500_LINE, UPS1500_BULLET, DEC20_EMAIL_B,
                     "UPS 1500 battery is past its recommended replace date."):
            self.assertEqual(self.v(text), "present", text)

    def test_false_overdue_ups3000_is_cleared(self):
        self.assertEqual(self.v("UPS 3000 battery replacement overdue."), "cleared")

    def test_indicator_two_is_present(self):
        self.assertEqual(self.v("UPS 3000 needs a new battery.",
                                indicator={"apc-ups-3000": 2.0}), "present")

    def test_identified_by_cited_date(self):
        text = "Rack UPS battery past due: last replace was 11/05/2020."
        self.assertEqual(self.v(text), "present")

    def test_agent_asked_when_unknown_mixed_or_unrelated(self):
        for text in ("The rack UPS battery is overdue.",           # no UPS named
                     "UPS 1500 and UPS 3000 batteries are overdue.",  # mixed
                     "UPS 3000 runtime ~21 min.",                 # not a battery claim
                     "worker4 battery overdue."):                 # not a UPS
            self.assertIsNone(self.v(text), text)

    def test_agent_asked_without_prometheus(self):
        with mock.patch.dict(os.environ, {"PROM_URL": ""}):
            self.assertIsNone(infra_verify.recheck_verdict(UPS1500_LINE, today=DEC20))

        def boom(_e):
            raise OSError("down")
        with mock.patch.dict(os.environ, {"PROM_URL": "http://p"}):
            self.assertIsNone(infra_verify.recheck_verdict(UPS1500_LINE, series=boom,
                                                           today=DEC20))


class BmcFamilyGap(unittest.TestCase):
    """Section 14: "fans/temperatures not exported" vs the BMC job's series."""

    # The 2026-12-31 email, verbatim.
    DEC31 = ("PROBLEM:\n\n- Storage host BMC telemetry gap: snmp-exporter-dell-idrac "
             "only exposes powerSupply* metrics; fan status, inlet temperature, and "
             "thermal zones are not exported. Next step: update the iDRAC SNMP "
             "exporter configuration to include fan, temperature, and thermal sensor OIDs.")

    @staticmethod
    def fam(fan=6, temp=4, psu=2, disk=8, fail=False):
        base = prom()
        counts = {"coolingDeviceReading": fan, "temperatureProbeReading": temp,
                  "powerSupplyStatus": psu, "physicalDiskComponentStatus": disk}

        def q(expr):
            for metric, n in counts.items():
                if expr == 'count(%s{job="%s"})' % (metric, infra_verify.BMC_JOB):
                    if fail:
                        raise OSError("prometheus down")
                    return [n] if n else []
            return base(expr)
        return q

    def test_dec31_email_dropped_when_families_present(self):
        logs = []
        out = infra_verify.verify(self.DEC31, log=logs.append, query=self.fam())
        self.assertTrue(triage_run.is_empty_finding(out), out)
        self.assertTrue(any("bmc-family-present" in m for m in logs), logs)

    def test_kept_when_a_named_family_has_no_series(self):
        for kw in ({"fan": 0}, {"temp": 0}, {"psu": 0}):
            out = infra_verify.verify(self.DEC31, query=self.fam(**kw))
            self.assertEqual(out, self.DEC31, kw)

    def test_kept_when_query_fails(self):
        out = infra_verify.verify(self.DEC31, query=self.fam(fail=True))
        self.assertEqual(out, self.DEC31)

    def test_unrelated_chunk_survives(self):
        body = self.DEC31 + "\n\n" + "- Node worker3 has a pending reboot; propose a window."
        out = infra_verify.verify(body, query=self.fam())
        self.assertNotIn("telemetry gap", out)
        self.assertIn("pending reboot", out)

    def test_gap_phrasings_detected(self):
        for s, fams in (
                ("The iDRAC exporter has no fan metrics.", ("fan",)),
                ("BMC temperature series are missing from the dell module.", ("temperature",)),
                ("iDRAC: fan and inlet readings are not scraped.", ("fan", "temperature")),
                ("iDRAC: fan and inlet readings are not being collected.", ("fan", "temperature")),
                ("BMC coverage gap: disks not walked.", ("disk",))):
            self.assertEqual(infra_verify.bmc_family_gap(s), fams, s)

    def test_hardware_faults_are_not_gap_claims(self):
        for s in ("beast iDRAC: PSU 2 missing, input lost since 04:10.",
                  "beast iDRAC: fan 3 failed; temperature not exported for that zone.",
                  "iDRAC: inlet temperature 41 C, fans not exported at full speed.",
                  "beast iDRAC: disk 2 predictive failure, not exported to the array yet.",
                  "Fan 4 reads 0 RPM on the storage host."):
            self.assertEqual(infra_verify.bmc_family_gap(s), (), s)

    def test_gap_without_family_falls_to_section_1(self):
        self.assertEqual(infra_verify.bmc_family_gap("iDRAC telemetry gap since 03:00."), ())
