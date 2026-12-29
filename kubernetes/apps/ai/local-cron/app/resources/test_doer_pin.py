"""`# doer: pinned` freezes a value against doer proposals -- run: python3 -m
unittest test_doer_pin. NOT shipped in the local-cron ConfigMap.

Drives the real find_and_apply against a temp clone, and main() with a mocked
agent, to prove a pinned value is never edited and the run ends silently.
"""
import contextlib
import io
import os
import tempfile
import unittest
from unittest import mock

for _k in ("AGENT_URL", "AGENT", "AGENT_NAME", "TITLE", "PROMPT", "REPO"):
    os.environ.setdefault(_k, "test")

import doer_pipeline  # noqa: E402

JOB = """---
apiVersion: longhorn.io/v1beta2
kind: RecurringJob
metadata:
  name: weekly-backups
spec:
  cron: "0 0 * * 5"
  task: "backup"
  retain: 4%s
  concurrency: 4
"""
REL = "kubernetes/apps/longhorn-system/longhorn/config/recurring-jobs.yaml"


class FindAndApplyPin(unittest.TestCase):
    def _clone(self, suffix):
        d = tempfile.mkdtemp()
        path = os.path.join(d, REL)
        os.makedirs(os.path.dirname(path))
        with open(path, "w", encoding="utf-8") as f:
            f.write(JOB % suffix)
        return d, path

    def _read(self, path):
        with open(path, encoding="utf-8") as f:
            return f.read()

    def test_pinned_increase_raises_and_leaves_file(self):
        d, path = self._clone("  # doer: pinned")
        with mock.patch.object(doer_pipeline, "CLONE", d):
            with self.assertRaises(doer_pipeline.Pinned):
                doer_pipeline.find_and_apply("set_retain", "weekly-backups", "8")
        self.assertEqual(self._read(path), JOB % "  # doer: pinned")

    def test_pinned_decrease_is_pinned_not_guard_failure(self):
        # The pin is checked before the increase-only guard, whose ValueError
        # would surface as a FAILED email.
        d, _ = self._clone("  # doer: pinned")
        with mock.patch.object(doer_pipeline, "CLONE", d):
            with self.assertRaises(doer_pipeline.Pinned):
                doer_pipeline.find_and_apply("set_retain", "weekly-backups", "2")

    def test_pinned_same_value_never_edits(self):
        # The trailing comment defeats the NOOP compare, so this lands on Pinned:
        # either way the run is silent and the file is untouched.
        d, path = self._clone("  # doer: pinned")
        with mock.patch.object(doer_pipeline, "CLONE", d):
            try:
                self.assertIsNone(doer_pipeline.find_and_apply("set_retain", "weekly-backups", "4"))
            except doer_pipeline.Pinned:
                pass
        self.assertEqual(self._read(path), JOB % "  # doer: pinned")

    # Unpinned lines use set_cron: it has no guard, so the test images (no ruamel,
    # which the guard needs) can run the real edit end to end.
    def test_unpinned_line_still_applies(self):
        d, path = self._clone("")
        with mock.patch.object(doer_pipeline, "CLONE", d):
            self.assertEqual(doer_pipeline.find_and_apply("set_cron", "weekly-backups", "0 1 * * 5"), REL)
        self.assertIn('  cron: "0 1 * * 5"\n', self._read(path))

    def test_pin_on_another_line_does_not_freeze_this_one(self):
        d, path = self._clone("  # doer: pinned")
        with mock.patch.object(doer_pipeline, "CLONE", d):
            self.assertEqual(doer_pipeline.find_and_apply("set_cron", "weekly-backups", "0 1 * * 5"), REL)
        self.assertIn("  retain: 4  # doer: pinned\n", self._read(path))

    def test_pinned_for_clause_raises(self):
        # set_for edits the `for:` line of a PrometheusRule alert: the pin holds there too.
        d = tempfile.mkdtemp()
        rel = "kubernetes/apps/observability/rule.yaml"
        path = os.path.join(d, rel)
        os.makedirs(os.path.dirname(path))
        rule = ("---\napiVersion: monitoring.coreos.com/v1\nkind: PrometheusRule\n"
                "spec:\n  groups:\n    - name: g\n      rules:\n        - alert: A\n"
                "          expr: up == 0\n          for: 2m  # doer: pinned\n")
        with open(path, "w", encoding="utf-8") as f:
            f.write(rule)
        with mock.patch.object(doer_pipeline, "CLONE", d):
            with self.assertRaises(doer_pipeline.Pinned):
                doer_pipeline.find_and_apply("set_for", "A", "5m")
        self.assertEqual(self._read(path), rule)

    def test_other_comment_is_not_a_pin(self):
        d, path = self._clone("")
        with open(path, "w", encoding="utf-8") as f:
            f.write((JOB % "").replace('"0 0 * * 5"', '"0 0 * * 5"  # doer: see notes'))
        with mock.patch.object(doer_pipeline, "CLONE", d):
            self.assertEqual(doer_pipeline.find_and_apply("set_cron", "weekly-backups", "0 1 * * 5"), REL)


class MainPinnedSilent(unittest.TestCase):
    REPLY = '```json\n{"action": "set_retain", "target": "weekly-backups", ' \
            '"new_value": "8", "rationale": "r"}\n```'

    def test_pinned_ends_silently_without_push(self):
        git = mock.Mock()
        notify = mock.Mock()
        buf = io.StringIO()
        with mock.patch.object(doer_pipeline, "ask_agent", return_value=(self.REPLY, "completed")), \
             mock.patch.object(doer_pipeline, "ALLOWED_ACTIONS", {"set_retain"}), \
             mock.patch.object(doer_pipeline, "TOKEN", "t"), \
             mock.patch.object(doer_pipeline, "REPO", "o/r"), \
             mock.patch.object(doer_pipeline.subprocess, "run"), \
             mock.patch.object(doer_pipeline, "git", git), \
             mock.patch.object(doer_pipeline, "find_and_apply",
                               side_effect=doer_pipeline.Pinned(REL)), \
             mock.patch.object(doer_pipeline, "gh_api") as gh, \
             mock.patch.object(doer_pipeline, "notify", notify), \
             contextlib.redirect_stdout(buf):
            doer_pipeline.main()
        self.assertIn("target pinned", buf.getvalue())
        self.assertNotIn(mock.call("push", "origin", mock.ANY), git.call_args_list)
        gh.assert_not_called()
        notify.assert_not_called()


if __name__ == "__main__":
    unittest.main()
