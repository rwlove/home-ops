"""Regression: Restricted-tier runners must never write agent reply text to
stdout (Vector ships it to Loki, 30-day retention) -- run: python3 -m unittest
test_no_reply_logging. NOT shipped in the local-cron ConfigMap.

Each test drives a runner's main() with a mocked agent whose reply carries a
unique marker, captures stdout, and asserts the marker never appears while the
result sentinel still does. Markers are synthetic: this repo is public.
"""
import contextlib
import io
import os
import unittest
from unittest import mock

for _k in ("AGENT_URL", "AGENT", "AGENT_NAME", "TITLE", "PROMPT"):
    os.environ.setdefault(_k, "test")

import a2a_client  # noqa: E402
import crusher_review  # noqa: E402
import crusher_weight_sync  # noqa: E402
import radar_brief  # noqa: E402
import triage_run  # noqa: E402

MARK = "ZZ-SYNTHETIC-REPLY-MARKER-91731"


def run_main(mod, **patches):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = mod.main()
    return rc, buf.getvalue()


class Fingerprint(unittest.TestCase):
    def test_shape_and_no_content(self):
        fp = a2a_client.fingerprint("secret words " + MARK)
        self.assertRegex(fp, r"^len=\d+ sha256=[0-9a-f]{8}$")
        self.assertNotIn(MARK, fp)

    def test_empty_and_none(self):
        self.assertTrue(a2a_client.fingerprint(None).startswith("len=0 "))
        self.assertEqual(a2a_client.fingerprint("a"), a2a_client.fingerprint("a"))


class CrusherReview(unittest.TestCase):
    def test_digest_not_logged(self):
        reply = "Weekly digest\n%s\nmore detail" % MARK
        with mock.patch.object(a2a_client, "call_agent", return_value=(reply, "completed")), \
             mock.patch.object(crusher_review, "notify_email", return_value=200), \
             mock.patch.object(crusher_review.memory_mcp_client, "write_weekly_observation",
                               return_value=(True, "ok")):
            rc, out = run_main(crusher_review)
        self.assertEqual(rc, 0)
        self.assertNotIn(MARK, out)
        self.assertIn("CRUSHER_REVIEW_RESULT=sent", out)

    def test_delivery_failure_still_not_logged(self):
        reply = "Weekly digest %s" % MARK
        with mock.patch.object(a2a_client, "call_agent", return_value=(reply, "completed")), \
             mock.patch.object(crusher_review, "notify_email", side_effect=OSError("boom")), \
             mock.patch.object(crusher_review.memory_mcp_client, "write_weekly_observation",
                               return_value=(True, "ok")):
            _, out = run_main(crusher_review)
        self.assertNotIn(MARK, out)
        self.assertIn("CRUSHER_REVIEW_RESULT=delivery-failed", out)


class CrusherWeightSync(unittest.TestCase):
    SENT = "WEIGHT_SYNC dry_run=false creates=1 updates=%d skips=2 errors=%d"

    def _run(self, reply, retry=None):
        calls = [(reply, "completed")] + ([(retry, "completed")] if retry is not None else [])
        with mock.patch.object(a2a_client, "call_agent", side_effect=calls), \
             mock.patch.object(crusher_weight_sync, "notify_email", return_value=200), \
             mock.patch.object(crusher_weight_sync.time, "sleep"):
            return run_main(crusher_weight_sync)

    def test_routine_run(self):
        _, out = self._run("%s\n%s" % (MARK, self.SENT % (0, 0)))
        self.assertNotIn(MARK, out)
        self.assertIn("CRUSHER_WEIGHT_SYNC_RESULT=silent", out)

    def test_correction_sent(self):
        _, out = self._run("%s\n%s" % (MARK, self.SENT % (1, 0)))
        self.assertNotIn(MARK, out)
        self.assertIn("CRUSHER_WEIGHT_SYNC_RESULT=sent", out)

    def test_no_sentinel(self):
        _, out = self._run("unparseable %s" % MARK)
        self.assertNotIn(MARK, out)
        self.assertIn("CRUSHER_WEIGHT_SYNC_RESULT=no-sentinel", out)

    def test_transient_retry_reply_not_logged(self):
        first = "%s connection reset\n%s" % (MARK, self.SENT % (0, 1))
        retry = "%s-RETRY\n%s" % (MARK, self.SENT % (0, 0))
        _, out = self._run(first, retry)
        self.assertNotIn(MARK, out)
        self.assertIn("parsed-after-retry", out)


class TriageRun(unittest.TestCase):
    def _run(self, reply):
        turn = {"session_id": "s", "task_id": "t"}
        with mock.patch.object(a2a_client, "call_agent_detail",
                               return_value=(reply, "completed", turn)), \
             mock.patch.object(triage_run, "notify_email"):
            return run_main(triage_run)

    def test_malformed_reply_not_logged(self):
        _, out = self._run("no tag here, just prose %s" % MARK)
        self.assertNotIn(MARK, out)
        self.assertIn("TRIAGE_RESULT=malformed", out)
        self.assertIn("sha256=", out)

    def test_allclear_reply_not_logged(self):
        _, out = self._run("ALL CLEAR\n%s" % MARK)
        self.assertNotIn(MARK, out)
        self.assertIn("TRIAGE_RESULT=allclear", out)


class RadarBrief(unittest.TestCase):
    def test_invoke_failed_reply_not_logged(self):
        with mock.patch.object(a2a_client, "call_agent", return_value=("err %s" % MARK, "failed")):
            rc, out = run_main(radar_brief)
        self.assertEqual(rc, 1)
        self.assertNotIn(MARK, out)
        self.assertIn("RADAR_BRIEF_RESULT=invoke-failed", out)

    def test_sent_brief_not_logged(self):
        with mock.patch.object(a2a_client, "call_agent", return_value=("hello", "completed")), \
             mock.patch.object(radar_brief, "fetch_fleet_tasks",
                               return_value=[{"id": 1, "title": MARK, "done": False}]), \
             mock.patch.object(radar_brief, "fetch_calendar_events", return_value=[]), \
             mock.patch.object(radar_brief, "notify_email", return_value=200):
            _, out = run_main(radar_brief)
        self.assertNotIn(MARK, out)
        self.assertIn("RADAR_BRIEF_RESULT=sent", out)


if __name__ == "__main__":
    unittest.main()
