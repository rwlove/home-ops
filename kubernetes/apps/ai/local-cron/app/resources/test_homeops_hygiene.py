"""Tests for homeops_hygiene's send-gate and digest extraction -- run:
python3 -m unittest test_homeops_hygiene. NOT shipped in the local-cron ConfigMap.

The regression body is modelled on the 2026-12-14 digest: ~25 lines of tool-call
narration plus a stray pre-tag paragraph above the FYI: tag, all of which was
mailed and pushed the findings past the 3800-char cap.
"""
import os
import unittest
from unittest import mock

# homeops_hygiene reads its required env at import time.
for _k in ("AGENT_URL", "AGENT", "AGENT_NAME", "TITLE", "PROMPT"):
    os.environ.setdefault(_k, "test")

import a2a_client  # noqa: E402
import homeops_hygiene  # noqa: E402

REPLY_1214 = """I'll start by reading the repo conventions and gathering context for all four audit areas.
Let me find the correct repo name and get the instructions files.
Now I have the correct repo: `rwlove/home-ops`. Let me read the conventions and start the sweep.
Now let me run the four-area sweep in parallel.
Let me check the konflate release notes to see if there's a release that fixed issue #434.
Let me verify one more thing -- the immich version condition vs what's deployed.

`&app` in metadata.name is a YAML anchor reference, not a resolved value. These are worth flagging.

FYI:
- **kubernetes/apps/media/immich/app/helmrelease.yaml** -- workaround immich#33466 not yet retireable: fix merged after our pinned release -> wait for the next release.
Let me double-check the webhook PR state.
- **kubernetes/apps/selfhosted/konflate/app/helmrelease.yaml** -- workaround konflate#434 not retireable: still OOMs at the default limit -> keep the 4Gi pin.
"""


class ExtractDigest(unittest.TestCase):
    def test_1214_narration_and_pretag_prose_dropped(self):
        d = homeops_hygiene.extract_digest(REPLY_1214)
        self.assertTrue(d.startswith("- **kubernetes/apps/media/immich/"))
        self.assertEqual(d.count("\n- **"), 1)  # both findings kept
        for gone in ("I'll start", "Let me", "Now let me", "Now I have",
                     "YAML anchor", "FYI:"):
            self.assertNotIn(gone, d)

    def test_bold_tag(self):
        self.assertEqual(homeops_hygiene.extract_digest("**FYI:** - **a.yaml** -- x -> y"),
                         "- **a.yaml** -- x -> y")

    def test_inline_fyi_is_not_a_tag(self):
        self.assertEqual(homeops_hygiene.extract_digest("Let me note FYI: something"), "")

    def test_bare_tag_is_empty(self):
        self.assertEqual(homeops_hygiene.extract_digest("Let me look.\nFYI:\n"), "")

    def test_finding_bullets_never_cut(self):
        d = homeops_hygiene.extract_digest("FYI:\n- I'll flag **x.yaml** -- a -> b")
        self.assertIn("x.yaml", d)


class DropNoAction(unittest.TestCase):
    def test_1214_all_items_are_no_action(self):
        d = homeops_hygiene.extract_digest(REPLY_1214)
        text, dropped, kept = homeops_hygiene.drop_no_action(d)
        self.assertEqual((dropped, kept, text), (2, 0, ""))

    def test_real_finding_kept_with_heading(self):
        d = ("## Workarounds\n"
             "- **a.yaml** -- workaround foo#1 not yet retireable -> wait\n"
             "  still open upstream\n"
             "## Schemas\n"
             "- **b.yaml** -- dead schema URL -> point at the kubernetes-json-schema mirror\n")
        text, dropped, kept = homeops_hygiene.drop_no_action(d)
        self.assertEqual((dropped, kept), (1, 1))
        self.assertNotIn("Workarounds", text)
        self.assertNotIn("still open", text)
        self.assertIn("## Schemas", text)
        self.assertIn("b.yaml", text)

    def test_retirable_candidate_kept(self):
        d = "- **c.yaml** -- workaround bar#2 retirable: fix in v1.2, we pin v1.3 -> remove it"
        self.assertEqual(homeops_hygiene.drop_no_action(d), (d, 0, 1))


class Cap(unittest.TestCase):
    def test_cuts_on_line_boundary(self):
        body = "\n".join("- **f%02d.yaml** -- %s" % (i, "x" * 60) for i in range(80))
        out = homeops_hygiene.cap(body)
        self.assertLessEqual(len(out), homeops_hygiene.MAX_BODY)
        self.assertTrue(body.startswith(out))
        self.assertEqual(body[len(out)], "\n")

    def test_short_unchanged(self):
        self.assertEqual(homeops_hygiene.cap("- a"), "- a")


class Gate(unittest.TestCase):
    def _run(self, reply):
        notify = mock.Mock(return_value=200)
        with mock.patch.object(a2a_client, "call_agent", return_value=(reply, "completed")), \
             mock.patch.object(homeops_hygiene, "notify_email", notify):
            rc = homeops_hygiene.main()
        self.assertEqual(rc, 0)
        return notify

    def test_1214_all_no_action_is_silent(self):
        self._run(REPLY_1214).assert_not_called()

    def test_mails_findings_only(self):
        notify = self._run(REPLY_1214 + "- **kubernetes/apps/x/app/helmrelease.yaml** -- dead schema URL -> fix it\n")
        body = notify.call_args[0][1]
        self.assertEqual(body, "- **kubernetes/apps/x/app/helmrelease.yaml** -- dead schema URL -> fix it")

    def test_allclear_silent(self):
        self._run("Let me check.\nALL CLEAR").assert_not_called()

    def test_finding_mentioning_all_clear_still_sent(self):
        self._run("FYI:\n- **a.yaml** -- schemas otherwise all clear; one dead URL -> fix").assert_called_once()

    def test_untagged_silent(self):
        self._run("Let me check everything.\nNothing to add.").assert_not_called()

    def test_bare_tag_silent(self):
        self._run("Let me check.\nFYI:").assert_not_called()


if __name__ == "__main__":
    unittest.main()
