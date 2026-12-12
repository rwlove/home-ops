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
NONCE = "abc123def456"
OTHER = "999999999999"
FIGURE = "balance $123,456 spend 4.5%"  # figure-like text that must never be logged


def today():
    return datetime.datetime.now(ET).date()


def out(n=NONCE):
    return "%s: run=%s synthetic" % (w.OUTPUT_MARK, n)


def fail(n=NONCE):
    return "%s: run=%s synthetic" % (w.FAILED_MARK, n)


def inputs(days_old=0, n=NONCE, source="ghostfolio", asof=None, split="applied",
           version="v-synthetic"):
    d = asof or (today() - datetime.timedelta(days=days_old)).isoformat()
    return ("%s: run=%s balances_source=%s as_of=%s split_401k=%s params_version=%s"
            % (w.INPUTS_MARK, n, source, d, split, version))


def settings(method="historical_average", defaults="none", n=NONCE):
    return ("%s: run=%s rate_method=%s frm=YFROM to=YTO assumed_defaults=%s"
            % (w.SETTINGS_MARK, n, method, defaults))


def good(n=NONCE):
    return [out(n), inputs(n=n), settings(n=n)]


OUT = out()
GOOD = good()


def run(reply, obs_seq, state="completed"):
    buf = io.StringIO()
    with mock.patch.object(a2a_client, "call_agent", return_value=(reply, state)) as ca, \
         mock.patch.object(w, "new_nonce", return_value=NONCE), \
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
        p = w.build_prompt("base", "Owl Retirement Plan Solve 2026-12-01", datetime.date(2026, 12, 1), NONCE)
        self.assertIn('EXACTLY "Owl Retirement Plan Solve 2026-12-01"', p)
        self.assertTrue(p.startswith("base"))
        self.assertIn("Today is 2026-12-01", p)
        self.assertIn("run=" + NONCE, p)


class Verification(unittest.TestCase):
    def test_ok_with_new_outputs(self):
        rc, out, ca, _ = run("REFRESHED ok " + MARK, [["x"], ["x"] + GOOD])
        self.assertEqual(rc, 0)
        self.assertIn("WARREN_REFRESH_RESULT=ok", out)
        self.assertNotIn(MARK, out)
        self.assertIn("RUN PARAMETERS", ca.call_args[0][2])

    def test_ok_token_but_no_new_outputs_fails(self):
        # prior successful run this month must not mask a failed retry
        rc, out, _, _ = run("REFRESHED ok " + MARK, [good(OTHER), good(OTHER)])
        self.assertEqual(rc, 1)
        self.assertIn("WARREN_REFRESH_RESULT=no-outputs", out)
        self.assertNotIn(MARK, out)

    def test_ok_token_with_recorded_failure_fails(self):
        rc, out, _, _ = run("REFRESHED ok", [[], GOOD + [fail()]])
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
    def check(self, obs_after, tag, reply="REFRESHED ok"):
        rc, o, _, _ = run(reply + " " + MARK + " " + FIGURE, [[], obs_after])
        self.assertEqual(rc, 0 if tag == "ok" else 1)
        self.assertIn("WARREN_REFRESH_RESULT=" + tag, o)
        self.assertNotIn(MARK, o)
        self.assertNotIn(FIGURE, o)
        self.assertNotIn("123,456", o)

    def test_fresh_and_correct_ok(self):
        self.check(GOOD, "ok")

    def test_stale_as_of(self):
        self.check([OUT, inputs(days_old=10), settings()], "stale-inputs")

    def test_future_as_of(self):
        self.check([OUT, inputs(days_old=-2), settings()], "stale-inputs")

    def test_time_suffix_parses(self):
        self.check([OUT, inputs(asof=today().isoformat() + "T09:00"), settings()], "ok")

    def test_wrong_source(self):
        self.check([OUT, inputs(source="prior-plan"), settings()], "stale-inputs")

    def test_split_not_applied(self):
        self.check([OUT, inputs(split="skipped"), settings()], "stale-inputs")

    def test_missing_params_version(self):
        o = inputs().replace(" params_version=v-synthetic", "")
        self.check([OUT, o, settings()], "stale-inputs")

    def test_empty_params_version(self):
        self.check([OUT, inputs(version=""), settings()], "stale-inputs")

    def test_missing_inputs(self):
        self.check([OUT, settings()], "stale-inputs")

    def test_unparseable_as_of(self):
        self.check([OUT, inputs(asof="soon"), settings()], "stale-inputs")

    def test_prior_attempt_observations_do_not_count(self):
        # an earlier attempt's complete, fresh set must not satisfy this run
        prior = good(OTHER)
        rc, o, _, _ = run("REFRESHED ok", [prior, prior + [OUT]])
        self.assertEqual(rc, 1)
        self.assertIn("WARREN_REFRESH_RESULT=stale-inputs", o)

    def test_interleaved_runs_matched_by_nonce(self):
        # a later write from the other run must not shadow this run's good set
        mixed = [out(OTHER), inputs(n=OTHER, source="bad"), settings("conservative", n=OTHER)]
        self.check(good() + mixed, "ok")
        self.check(mixed[:1] + good() + mixed[1:], "ok")

    def test_interleaved_other_run_bad_does_not_fail_ours(self):
        self.check([inputs(n=OTHER, days_old=30)] + good() + [settings("conservative", n=OTHER)], "ok")

    def test_wrong_rate_method(self):
        self.check([OUT, inputs(), settings("conservative")], "wrong-rates")

    def test_missing_settings(self):
        self.check([OUT, inputs()], "wrong-rates")

    def test_assumed_default_rate_method(self):
        self.check([OUT, inputs(), settings(defaults="rate_method")], "wrong-rates")

    def test_assumed_default_in_list(self):
        self.check([OUT, inputs(), settings(defaults="heirs_tax_rate, state")], "wrong-rates")

    def test_assumed_default_asset_allocation(self):
        self.check([OUT, inputs(), settings(defaults="asset_allocation")], "wrong-rates")

    def test_assumed_default_final_allocation(self):
        self.check([OUT, inputs(), settings(defaults="final_allocation")], "wrong-rates")

    def test_assumed_default_cost_basis(self):
        self.check([OUT, inputs(), settings(defaults="cost_basis")], "wrong-rates")

    def test_assumed_default_json_list(self):
        self.check([OUT, inputs(), settings(defaults='["slcsp", "Initial_Allocation"]')], "wrong-rates")

    def test_assumed_default_quoted_punct(self):
        self.check([OUT, inputs(), settings(defaults="'state'.")], "wrong-rates")

    def test_assumed_default_multiline(self):
        self.check([OUT, inputs(), settings(defaults="heirs_tax_rate,\nslcsp,\n  cost_basis")], "wrong-rates")

    def test_benign_assumed_defaults_ok(self):
        self.check([OUT, inputs(), settings(defaults="heirs_tax_rate,slcsp")], "ok")

    def test_prompt_requires_marks_and_nonce(self):
        p = w.build_prompt("base", "n", datetime.date(2026, 12, 1), NONCE)
        self.assertIn(w.INPUTS_MARK, p)
        self.assertIn(w.SETTINGS_MARK, p)
        self.assertIn("split_401k=applied", p)

    def test_forbidden_defaults_cover_contract(self):
        for n in ("rate_method", "initial_allocation", "final_allocation",
                  "asset_allocation", "state", "cost_basis"):
            self.assertIn(n, w.FORBIDDEN_DEFAULTS)


if __name__ == "__main__":
    unittest.main()
