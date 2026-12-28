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

for _k in ("AGENT_URL", "AGENT", "AGENT_NAME", "TITLE", "PROMPT", "REPO"):
    os.environ.setdefault(_k, "test")

import a2a_client  # noqa: E402
import arnold_queue_check  # noqa: E402
import crusher_review  # noqa: E402
import crusher_weight_sync  # noqa: E402
import doer_pipeline  # noqa: E402
import homeops_hygiene  # noqa: E402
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

    def test_persistent_errors_exit_nonzero_after_email(self):
        # Logical error (no transient marker): no retry, email sent, exit 3.
        sent = []
        with mock.patch.object(a2a_client, "call_agent",
                               return_value=("bad value %s\n%s" % (MARK, self.SENT % (0, 2)), "completed")) as ca, \
             mock.patch.object(crusher_weight_sync, "notify_email",
                               side_effect=lambda *a: sent.append(a) or 200), \
             mock.patch.object(crusher_weight_sync.time, "sleep"):
            rc, out = run_main(crusher_weight_sync)
        self.assertEqual(rc, crusher_weight_sync.EXIT_SYNC_ERRORS)
        self.assertEqual(rc, 3)
        self.assertEqual(ca.call_count, 1)
        self.assertEqual(len(sent), 1)
        self.assertIn("CRUSHER_WEIGHT_SYNC_RESULT=failed errors=2", out)
        self.assertNotIn(MARK, out)

    def test_transient_error_cleared_by_retry_exits_zero(self):
        rc, _ = self._run("connection reset\n" + self.SENT % (0, 1), self.SENT % (0, 0))
        self.assertEqual(rc, 0)

    def test_transient_error_persisting_after_retry_exits_nonzero(self):
        rc, out = self._run("connection reset\n" + self.SENT % (0, 1),
                            "connection reset\n" + self.SENT % (0, 1))
        self.assertEqual(rc, 3)
        self.assertIn("parsed-after-retry", out)

    def test_error_exit_even_if_email_delivery_fails(self):
        with mock.patch.object(a2a_client, "call_agent",
                               return_value=("bad\n" + self.SENT % (0, 1), "completed")), \
             mock.patch.object(crusher_weight_sync, "notify_email", side_effect=OSError("x")):
            rc, out = run_main(crusher_weight_sync)
        self.assertEqual(rc, 3)
        self.assertIn("delivery-failed", out)

    def test_updates_without_errors_exit_zero(self):
        rc, _ = self._run(self.SENT % (1, 0))
        self.assertEqual(rc, 0)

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

    def test_recheck_item_dropped_before_wait_not_logged(self):
        reply = ("RECHECK:\n- [cilium/%s] Cilium flow table utilization — "
                 "monitor if it stabilizes after capacity is adjusted." % MARK)
        env = {"RECHECK_DELAY_SECONDS": "900", "CILIUM_VERIFY_FLOWS": "true",
               "PROM_URL": "http://prom.example.test"}
        with mock.patch.dict(os.environ, env), \
             mock.patch.object(triage_run.cilium_verify, "_query",
                               side_effect=lambda _u, e: [0.1] if "pressure" in e else [0.0]), \
             mock.patch.object(triage_run.time, "sleep"):
            _, out = self._run(reply)
        self.assertNotIn(MARK, out)
        self.assertIn("dropped 1 RECHECK item(s) before the wait", out)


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


class HomeopsHygiene(unittest.TestCase):
    def _run(self, reply, state="completed"):
        with mock.patch.object(a2a_client, "call_agent", return_value=(reply, state)), \
             mock.patch.object(homeops_hygiene, "notify_email", return_value=200):
            return run_main(homeops_hygiene)

    def test_sent_digest_not_logged(self):
        _, out = self._run("FYI: weekly hygiene\n%s" % MARK)
        self.assertNotIn(MARK, out)
        self.assertIn("HYGIENE_RESULT=sent", out)
        self.assertIn("sha256=", out)

    def test_malformed_not_logged(self):
        _, out = self._run("untagged prose %s" % MARK)
        self.assertNotIn(MARK, out)
        self.assertIn("HYGIENE_RESULT=malformed", out)

    def test_non_english_not_logged(self):
        _, out = self._run("FYI: \u4f60\u597d\u4e16\u754c %s" % MARK)
        self.assertNotIn(MARK, out)
        self.assertIn("HYGIENE_RESULT=non-english", out)

    def test_allclear_not_logged(self):
        _, out = self._run("ALL CLEAR %s" % MARK)
        self.assertNotIn(MARK, out)
        self.assertIn("HYGIENE_RESULT=allclear", out)

    def test_delivery_failure_not_logged(self):
        with mock.patch.object(a2a_client, "call_agent",
                               return_value=("FYI: digest %s" % MARK, "completed")), \
             mock.patch.object(homeops_hygiene, "notify_email",
                               side_effect=OSError("echo %s" % MARK)):
            _, out = run_main(homeops_hygiene)
        self.assertNotIn(MARK, out)
        self.assertIn("HYGIENE_RESULT=delivery-failed", out)


class ArnoldQueueCheck(unittest.TestCase):
    def _run(self, reply, notify=None):
        notify = notify or mock.Mock(return_value=200)
        with mock.patch.object(a2a_client, "call_agent", return_value=(reply, "completed")), \
             mock.patch.object(arnold_queue_check, "notify_email", notify):
            return run_main(arnold_queue_check)

    def test_sent_reminder_not_logged(self):
        _, out = self._run("REMIND: queue is stale %s" % MARK)
        self.assertNotIn(MARK, out)
        self.assertIn("ARNOLD_QUEUE_RESULT=sent", out)
        self.assertIn("sha256=", out)

    def test_none_not_logged(self):
        _, out = self._run("NONE %s" % MARK)
        self.assertNotIn(MARK, out)
        self.assertIn("ARNOLD_QUEUE_RESULT=none", out)

    def test_delivery_failure_not_logged(self):
        _, out = self._run("REMIND: queue is stale %s" % MARK,
                           notify=mock.Mock(side_effect=OSError("echo %s" % MARK)))
        self.assertNotIn(MARK, out)
        self.assertIn("ARNOLD_QUEUE_RESULT=delivery-failed", out)


class DoerPipeline(unittest.TestCase):
    def _run(self, reply, token=""):
        with mock.patch.object(doer_pipeline, "ask_agent", return_value=(reply, "completed")), \
             mock.patch.object(doer_pipeline, "ALLOWED_ACTIONS", {"set_cron", "set_retain"}), \
             mock.patch.object(doer_pipeline, "TOKEN", token), \
             mock.patch.object(doer_pipeline, "notify"):
            return run_main(doer_pipeline)

    def test_no_proposal_reply_not_logged(self):
        _, out = self._run("nothing actionable %s" % MARK)
        self.assertNotIn(MARK, out)
        self.assertIn("no valid proposal", out)
        self.assertIn("sha256=", out)

    def test_rejected_proposal_not_logged(self):
        reply = '```json\n{"action": "set_cron", "target": "%s", "new_value": "%s", ' \
                '"rationale": "%s"}\n```' % (MARK, MARK, MARK)
        _, out = self._run(reply)
        self.assertNotIn(MARK, out)
        self.assertIn("REJECTED (validation)", out)

    def test_bad_action_not_logged(self):
        reply = '```json\n{"action": "%s", "target": "t", "new_value": "1"}\n```' % MARK
        _, out = self._run(reply)
        self.assertNotIn(MARK, out)
        self.assertIn("REJECTED (validation)", out)

    def test_accepted_inert_target_not_logged(self):
        reply = '```json\n{"action": "set_retain", "target": "%s", "new_value": "7", ' \
                '"rationale": "%s"}\n```\n%s' % (MARK, MARK, MARK)
        _, out = self._run(reply)
        self.assertNotIn(MARK, out)
        self.assertIn("proposal ACCEPTED: action=set_retain", out)
        self.assertIn("INERT (no token)", out)


class DoerPriorPR(unittest.TestCase):
    """A proposal whose deterministic branch already has a PR must never push again:
    a closed PR means Rob declined it, and its leftover branch rejects the push."""

    REPLY = '```json\n{"action": "set_retain", "target": "weekly-backups", ' \
            '"new_value": "9", "rationale": "%s"}\n```' % MARK

    def _run(self, prior):
        git = mock.Mock()
        notify = mock.Mock()
        with mock.patch.object(doer_pipeline, "ask_agent", return_value=(self.REPLY, "completed")), \
             mock.patch.object(doer_pipeline, "ALLOWED_ACTIONS", {"set_retain"}), \
             mock.patch.object(doer_pipeline, "TOKEN", "t"), \
             mock.patch.object(doer_pipeline, "REPO", "o/r"), \
             mock.patch.object(doer_pipeline.subprocess, "run"), \
             mock.patch.object(doer_pipeline, "git", git), \
             mock.patch.object(doer_pipeline, "find_and_apply", return_value="f.yaml"), \
             mock.patch.object(doer_pipeline, "gh_api", return_value=prior) as gh, \
             mock.patch.object(doer_pipeline, "notify", notify):
            _, out = run_main(doer_pipeline)
        return out, git, notify, gh

    def test_closed_pr_is_declined_silent_no_push(self):
        out, git, notify, gh = self._run([{"state": "closed", "html_url": "u/1"}])
        self.assertIn("state=all", gh.call_args_list[0][0][1])
        self.assertIn("previously declined", out)
        self.assertNotIn(MARK, out)
        self.assertNotIn(mock.call("push", "origin", mock.ANY), git.call_args_list)
        notify.assert_not_called()

    def test_open_pr_silent_no_push(self):
        out, git, notify, _ = self._run([{"state": "open", "html_url": "u/2"}])
        self.assertIn("PR already open", out)
        self.assertNotIn(mock.call("push", "origin", mock.ANY), git.call_args_list)
        notify.assert_not_called()


if __name__ == "__main__":
    unittest.main()
