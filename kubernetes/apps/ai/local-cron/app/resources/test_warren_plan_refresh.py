"""Tests for warren_plan_refresh.py -- run: cd resources && PYTHONPATH=. python3
-m unittest test_warren_plan_refresh. NOT shipped in the local-cron ConfigMap.
Markers are synthetic: this repo is public."""
import contextlib
import datetime
import io
import os
import unittest
from unittest import mock
from zoneinfo import ZoneInfo

for _k, _v in (("AGENT_URL", "http://unused"), ("AGENT", "warren"), ("PROMPT", "base prompt")):
    os.environ.setdefault(_k, _v)

import a2a_client  # noqa: E402
import warren_plan_refresh as w  # noqa: E402

MARK = "ZZ-SYNTHETIC-REPLY-MARKER-55120"
ET = ZoneInfo("America/New_York")
OUT = w.OUTPUT_MARK + ": synthetic"
FAIL = w.FAILED_MARK + ": synthetic"


def today():
    return datetime.datetime.now(ET).date()


def inputs(days_old=0):
    d = today() - datetime.timedelta(days=days_old)
    return "%s: balances_source=ghostfolio as_of=%s" % (w.INPUTS_MARK, d.isoformat())


def settings(method="historical_average", defaults="none"):
    return ("%s: rate_method=%s frm=YFROM to=YTO assumed_defaults=%s"
            % (w.SETTINGS_MARK, method, defaults))


GOOD = [OUT, inputs(), settings()]


def run(reply, obs_seq, state="completed"):
    buf = io.StringIO()
    with mock.patch.object(a2a_client, "call_agent", return_value=(reply, state)) as ca, \
         mock.patch.object(w.memory_mcp_client, "get_observations", side_effect=obs_seq) as go, \
         contextlib.redirect_stdout(buf):
        rc = w.main()
    return rc, buf.getvalue(), ca, go


class Naming(unittest.TestCase):
    def test_month_in_et(self):
        # 02:00 UTC Dec 1 is still Nov 30 in New York.
        n = datetime.datetime(2026, 12, 1, 2, 0, tzinfo=datetime.timezone.utc).astimezone(ET)
        self.assertEqual(w.entity_name(n), "Owl Retirement Plan Solve 2026-11-01")

    def test_same_month_same_name(self):
        a = w.entity_name(datetime.datetime(2026, 12, 1, 9, 0, tzinfo=ET))
        b = w.entity_name(datetime.datetime(2026, 12, 5, 9, 0, tzinfo=ET))
        self.assertEqual(a, b)

    def test_prompt_carries_exact_name(self):
        p = w.build_prompt("base", "Owl Retirement Plan Solve 2026-12-01")
        self.assertIn('EXACTLY "Owl Retirement Plan Solve 2026-12-01"', p)
        self.assertTrue(p.startswith("base"))


class Verification(unittest.TestCase):
    def test_ok_with_new_outputs(self):
        rc, out, ca, _ = run("REFRESHED ok " + MARK, [["x"], ["x"] + GOOD])
        self.assertEqual(rc, 0)
        self.assertIn("WARREN_REFRESH_RESULT=ok", out)
        self.assertNotIn(MARK, out)
        self.assertIn("RUN PARAMETERS", ca.call_args[0][2])

    def test_ok_token_but_no_new_outputs_fails(self):
        # prior successful run this month must not mask a failed retry
        rc, out, _, _ = run("REFRESHED ok " + MARK, [[OUT] + GOOD[1:], [OUT] + GOOD[1:]])
        self.assertEqual(rc, 1)
        self.assertIn("WARREN_REFRESH_RESULT=no-outputs", out)
        self.assertNotIn(MARK, out)

    def test_ok_token_with_recorded_failure_fails(self):
        rc, out, _, _ = run("REFRESHED ok", [[], GOOD + [FAIL]])
        self.assertEqual(rc, 1)
        self.assertIn("WARREN_REFRESH_RESULT=solve-failed", out)

    def test_memory_unreadable_after(self):
        rc, out, _, _ = run("REFRESHED ok", [[], None])
        self.assertEqual(rc, 1)
        self.assertIn("WARREN_REFRESH_RESULT=unverified", out)

    def test_memory_unreadable_before_skips_agent(self):
        rc, out, ca, _ = run("REFRESHED ok", [None])
        self.assertEqual(rc, 1)
        ca.assert_not_called()
        self.assertIn("WARREN_REFRESH_RESULT=memory-unreadable", out)

    def test_error_reply_unchanged_and_no_readback(self):
        rc, out, _, go = run("ERROR: " + MARK, [[]])
        self.assertEqual(rc, 1)
        self.assertIn("WARREN_REFRESH_RESULT=error", out)
        self.assertNotIn(MARK, out)
        self.assertEqual(go.call_count, 1)

    def test_unexpected_reply_not_logged(self):
        rc, out, _, _ = run("prose " + MARK, [[]])
        self.assertEqual(rc, 1)
        self.assertNotIn(MARK, out)


class InputsAndSettings(unittest.TestCase):
    def test_fresh_and_correct_ok(self):
        rc, out, _, _ = run("REFRESHED ok", [[], GOOD])
        self.assertEqual(rc, 0)
        self.assertIn("WARREN_REFRESH_RESULT=ok", out)

    def test_stale_as_of(self):
        rc, out, _, _ = run("REFRESHED ok", [[], [OUT, inputs(days_old=10), settings()]])
        self.assertEqual(rc, 1)
        self.assertIn("WARREN_REFRESH_RESULT=stale-inputs", out)

    def test_missing_inputs(self):
        rc, out, _, _ = run("REFRESHED ok", [[], [OUT, settings()]])
        self.assertEqual(rc, 1)
        self.assertIn("WARREN_REFRESH_RESULT=stale-inputs", out)

    def test_unparseable_as_of(self):
        bad = w.INPUTS_MARK + ": balances_source=ghostfolio as_of=soon"
        rc, out, _, _ = run("REFRESHED ok", [[], [OUT, bad, settings()]])
        self.assertIn("WARREN_REFRESH_RESULT=stale-inputs", out)

    def test_prior_attempt_inputs_do_not_count(self):
        # an earlier attempt's fresh INPUTS must not satisfy this run
        prior = [OUT, inputs(), settings()]
        rc, out, _, _ = run("REFRESHED ok", [prior, prior + [OUT]])
        self.assertEqual(rc, 1)
        self.assertIn("WARREN_REFRESH_RESULT=stale-inputs", out)

    def test_wrong_rate_method(self):
        rc, out, _, _ = run("REFRESHED ok", [[], [OUT, inputs(), settings("conservative")]])
        self.assertEqual(rc, 1)
        self.assertIn("WARREN_REFRESH_RESULT=wrong-rates", out)

    def test_missing_settings(self):
        rc, out, _, _ = run("REFRESHED ok", [[], [OUT, inputs()]])
        self.assertIn("WARREN_REFRESH_RESULT=wrong-rates", out)

    def test_assumed_default_rate_method(self):
        rc, out, _, _ = run("REFRESHED ok", [[], [OUT, inputs(), settings(defaults="rate_method")]])
        self.assertEqual(rc, 1)
        self.assertIn("WARREN_REFRESH_RESULT=wrong-rates", out)

    def test_assumed_default_state_in_list(self):
        rc, out, _, _ = run("REFRESHED ok",
                            [[], [OUT, inputs(), settings(defaults="heirs_tax_rate, state")]])
        self.assertIn("WARREN_REFRESH_RESULT=wrong-rates", out)

    def test_benign_assumed_defaults_ok(self):
        rc, out, _, _ = run("REFRESHED ok",
                            [[], [OUT, inputs(), settings(defaults="heirs_tax_rate,slcsp")]])
        self.assertEqual(rc, 0)

    def test_prompt_requires_marks(self):
        p = w.build_prompt("base", "n")
        self.assertIn(w.INPUTS_MARK, p)
        self.assertIn(w.SETTINGS_MARK, p)


if __name__ == "__main__":
    unittest.main()
