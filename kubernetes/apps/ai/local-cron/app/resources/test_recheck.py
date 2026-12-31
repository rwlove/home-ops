"""Tests for recheck.py and triage_run's transient-recheck path -- run:
    PYTHONPATH=. python3 -m unittest test_recheck

All resource names are invented placeholders. memory-mcp and the agent are
stubbed; time.sleep is patched out.
"""
import datetime
import json
import os
import unittest
from unittest import mock

for _k in ("AGENT_URL", "AGENT", "AGENT_NAME", "TITLE", "PROMPT"):
    os.environ.setdefault(_k, "test")

import recheck  # noqa: E402
import triage_run  # noqa: E402

NOW = datetime.datetime(2026, 12, 6, 12, 0, tzinfo=datetime.timezone.utc)

PROBLEM_ITEM = ("- **demo/app-a** PVC 95% full. Proposed fix: expand the PVC to "
                "20Gi in its helmrelease.")
TRANSIENT = ("- [demo/deploy/app-b/rollout] Deployment app-b has 1/2 replicas "
             "unavailable mid-rollout; propose waiting for the rollout, then "
             "checking its events.")


def ev(key, kind, run, hours_ago):
    return recheck.event(key, kind, run, NOW - datetime.timedelta(hours=hours_ago))


class Split(unittest.TestCase):
    def test_problem_and_recheck_sections(self):
        text = "PROBLEM:\n" + PROBLEM_ITEM + "\n\nRECHECK:\n" + TRANSIENT
        problem, items = recheck.split(text)
        self.assertEqual(problem, "PROBLEM:\n" + PROBLEM_ITEM)
        self.assertEqual(items[0]["key"], "demo/deploy/app-b/rollout")
        self.assertTrue(items[0]["desc"].startswith("Deployment app-b"))

    def test_recheck_only(self):
        problem, items = recheck.split("**RECHECK:**\n" + TRANSIENT)
        self.assertEqual(problem, "")
        self.assertEqual(len(items), 1)

    def test_item_on_tag_line_and_continuation(self):
        _, items = recheck.split("RECHECK: [a/b] pod restarting\n  since 2 minutes ago")
        self.assertEqual(items, [{"key": "a/b",
                                  "desc": "pod restarting since 2 minutes ago"}])

    def test_later_problem_tag_ends_section(self):
        text = "RECHECK:\n" + TRANSIENT + "\nPROBLEM:\n" + PROBLEM_ITEM
        problem, items = recheck.split(text)
        self.assertIn("PVC 95% full", problem)
        self.assertEqual(len(items), 1)

    def test_none_and_empty_section(self):
        self.assertEqual(recheck.split("ALL CLEAR\nRECHECK: none")[1], [])
        self.assertEqual(recheck.split("ALL CLEAR\nRECHECK:\n- None")[1], [])

    def test_no_key_gets_stable_auto_key(self):
        _, a = recheck.split("RECHECK:\n- pod x restarted 3 times")
        _, b = recheck.split("RECHECK:\n- Pod X restarted 4 times.")
        self.assertTrue(a[0]["key"].startswith("auto-"))
        self.assertEqual(a[0]["key"], b[0]["key"])

    def test_bad_key_is_part_of_description(self):
        _, items = recheck.split("RECHECK:\n- [has space] thing broke")
        self.assertTrue(items[0]["key"].startswith("auto-"))
        self.assertEqual(items[0]["desc"], "[has space] thing broke")

    def test_dedupe_and_cap(self):
        lines = "\n".join("- [k%d] item %d" % (i % 7, i) for i in range(20))
        _, items = recheck.split("RECHECK:\n" + lines)
        self.assertEqual(len(items), recheck.MAX_ITEMS)
        self.assertEqual(len({i["key"] for i in items}), recheck.MAX_ITEMS)

    def test_no_recheck_tag_leaves_text_alone(self):
        for tail in ("recheck the PVC later", "RECHECK the PVC later", "Recheck: later"):
            text = "PROBLEM:\n" + PROBLEM_ITEM + "\n" + tail
            self.assertEqual(recheck.split(text), (text, []), tail)


class MailShape(unittest.TestCase):
    def test_strip_tag(self):
        self.assertEqual(recheck.strip_tag("PROBLEM:\n- a\n- b"), "- a\n- b")
        self.assertEqual(recheck.strip_tag("**PROBLEM:** x is down"), "x is down")
        self.assertEqual(recheck.strip_tag("PROBLEMS\n- a"), "- a")
        self.assertEqual(recheck.strip_tag("- a\nPROBLEM: b"), "- a\nPROBLEM: b")
        self.assertEqual(recheck.strip_tag("Problematic sensor"), "Problematic sensor")

    def test_drop_stale_recheck_note(self):
        f = recheck.drop_stale_recheck_note
        # The 2026-12-20 06:18 mail line (the camera had been re-checked already).
        self.assertEqual(
            f("observability/probe/reolink-frontdoor/BlackboxIoTDeviceUnreachable"
              " \u2014 probe_success=0; recheck in 15 min"),
            "observability/probe/reolink-frontdoor/BlackboxIoTDeviceUnreachable"
            " \u2014 probe_success=0")
        self.assertEqual(f("x is down. Re-check in 15m."), "x is down")
        self.assertEqual(f("x is down, recheck again in ~10 minutes"), "x is down")
        self.assertEqual(f("x down \u2014 recheck in 15 min. Proposed fix: restart x."),
                         "x down. Proposed fix: restart x.")
        # Not a stale note: no duration, or a different verb.
        self.assertEqual(f("recheck the PVC size first"), "recheck the PVC size first")
        self.assertEqual(f("check in 15 min"), "check in 15 min")
        # All there is: kept, so the item never mails empty.
        self.assertEqual(f("recheck in 15 min"), "recheck in 15 min")

    def test_recheck_mail_strips_stale_note(self):
        it = {"key": "k1", "origin": "problem", "desc": "d",
              "text": "probe reolink-frontdoor down \u2014 probe_success=0; recheck in 15 min"}
        body = triage_run.recheck_mail([(it, "present")])
        self.assertEqual(body, "- probe reolink-frontdoor down \u2014 probe_success=0")

    def test_as_bullet(self):
        self.assertEqual(recheck.as_bullet("1. x\nmore"), "- x\n  more")
        self.assertEqual(recheck.as_bullet("**x** down"), "- **x** down")

    def test_problem_items_one_per_chunk(self):
        items = recheck.problem_items("PROBLEM:\n" + PROBLEM_ITEM + "\n- second, "
                                      "with\n  a continuation line")
        self.assertEqual(len(items), 2)
        self.assertTrue(all(i["origin"] == "problem" for i in items))
        self.assertTrue(items[0]["key"].startswith("auto-"))
        self.assertEqual(items[1]["desc"], "second, with a continuation line")
        self.assertIn("\n", items[1]["text"])
        self.assertEqual(recheck.problem_items("PROBLEM:\n" + PROBLEM_ITEM * 1
                                               + "\n" + PROBLEM_ITEM)[0:2],
                         recheck.problem_items("PROBLEM:\n" + PROBLEM_ITEM)[0:2])

    def test_problem_items_keep_proposal_with_its_finding(self):
        # 2026-12-31 storage mail: each finding and its "Propose:" were separate
        # bullets, rechecked separately; the finding came back inconclusive and
        # only its orphaned proposal was mailed.
        items = recheck.problem_items(
            "PROBLEM:\n- `demo/vol-a` -- no backups.\n"
            "- **Propose:** trigger a backup of vol-a.\n"
            "- `demo/vol-b` -- no backups.\n"
            "- **Propose:** trigger a backup, then verify.")
        self.assertEqual(len(items), 2)
        self.assertIn("vol-a", items[0]["desc"])
        self.assertIn("Propose:** trigger a backup of vol-a", items[0]["desc"])
        self.assertEqual(recheck.as_bullet(items[1]["text"]),
                         "- `demo/vol-b` -- no backups.\n"
                         "  - **Propose:** trigger a backup, then verify.")

    def test_problem_items_repeated_tag(self):
        # The model tagged every finding; none of the tags reaches the mail.
        items = recheck.problem_items(
            "PROBLEM: x is down. Proposed fix: restart x.\n\n"
            "PROBLEM: y is full. Proposed fix: expand y.\n\n"
            "- **PROBLEM:** z failed. Proposed fix: rerun z.")
        self.assertEqual(len(items), 3)
        for it in items:
            self.assertNotIn("PROBLEM", it["text"])
            self.assertNotIn("PROBLEM", it["desc"])
            self.assertNotIn("PROBLEM", recheck.as_bullet(it["text"]))
        self.assertEqual(items[1]["desc"], "y is full. Proposed fix: expand y.")


class Verdicts(unittest.TestCase):
    ITEMS = [{"key": "a/b", "desc": "x"}, {"key": "c.d", "desc": "y"},
             {"key": "e", "desc": "z"}]

    def test_parse(self):
        text = "[a/b] STILL PRESENT\n- [ c.d ] cleared\nsomething about e"
        self.assertEqual(recheck.parse_verdicts(text, self.ITEMS),
                         {"a/b": "present", "c.d": "cleared", "e": None})

    def test_key_is_literal_not_regex(self):
        self.assertEqual(recheck.parse_verdicts("[cxd] CLEARED", [{"key": "c.d"}]),
                         {"c.d": None})


class Recurrence(unittest.TestCase):
    def test_counts_distinct_earlier_runs_in_window(self):
        hist = [ev("k", "flagged", "r1", 30), ev("k", "cleared", "r1", 30),
                ev("k", "flagged", "r2", 20), ev("k", "flagged", "r2", 20),
                ev("k", "flagged", "old", 24 * 8), ev("other", "flagged", "r3", 1),
                ev("k", "flagged", "now", 0)]
        self.assertEqual(recheck.prior_flags(hist, "k", "now", 7, NOW), 2)

    def test_mail_resets_count(self):
        hist = [ev("k", "flagged", "r1", 30), ev("k", "flagged", "r2", 20),
                ev("k", "recurring", "r2", 20), ev("k", "flagged", "r3", 10)]
        self.assertEqual(recheck.prior_flags(hist, "k", "now", 7, NOW), 1)

    def test_legacy_mailed_event_resets_count(self):
        hist = [ev("k", "flagged", "r1", 30), ev("k", "flagged", "r2", 20),
                ev("k", "mailed", "r2", 20), ev("k", "flagged", "r3", 10)]
        self.assertEqual(recheck.prior_flags(hist, "k", "now", 7, NOW), 1)

    def test_recurrence_event_does_not_reset_count(self):
        hist = [ev("k", "flagged", "r1", 30), ev("k", "flagged", "r2", 20),
                ev("k", "recurrence", "r2", 20), ev("k", "cleared", "r2", 20),
                ev("k", "flagged", "r3", 10)]
        self.assertEqual(recheck.prior_flags(hist, "k", "now", 7, NOW), 3)

    def test_unknown_history_and_junk(self):
        self.assertIsNone(recheck.prior_flags(None, "k", "now", 7, NOW))
        self.assertEqual(recheck.prior_flags(["not json", "{}"], "k", "now", 7, NOW), 0)


class Store:
    """In-memory memory-mcp stand-in."""
    def __init__(self, history=None, fail=False):
        self.obs = list(history or [])
        self.fail = fail

    def get(self, _entity):
        return None if self.fail else list(self.obs)

    def append(self, _entity, content, *_a, **_k):
        if self.fail:
            return False
        self.obs.append(content)
        return True


def run_main(replies, store=None, delay="900", tool_calls=3, states=None,
             prom=None, am=None):
    """Run triage_run.main() with canned agent replies (one per call). `prom`
    maps a PromQL expression to its result list (enables the alert path).
    `am` maps an alert name to Alertmanager's unsuppressed label sets, or to
    an exception it raises (enables the silence lookup)."""
    store = store or Store()
    calls, logs = [], []

    def agent(_url, _agent, prompt, budget=0, message_id=""):
        calls.append((prompt, message_id))
        n = len(calls) - 1
        state = states[n] if states else "completed"
        return replies[n], state, {"session_id": "s", "task_id": "t"}

    def alertmanager(_url, name):
        v = (am or {}).get(name, [])
        if isinstance(v, Exception):
            raise v
        return v

    env = {"RECHECK_DELAY_SECONDS": delay, "PROM_URL": "http://prom" if prom else "",
           "ALERTMANAGER_URL": "http://am" if am is not None else ""}
    with mock.patch.object(triage_run, "_alertmanager_active",
                           side_effect=alertmanager), \
            mock.patch.object(triage_run.observability_verify, "_query",
                           side_effect=lambda _u, e: (prom or {}).get(e, [])), \
            mock.patch.object(triage_run.a2a_client, "turn_tool_calls",
                              return_value=tool_calls), \
            mock.patch.object(triage_run.a2a_client, "call_agent_detail",
                              side_effect=agent), \
            mock.patch.object(triage_run.memory_mcp_client, "get_observations",
                              side_effect=store.get), \
            mock.patch.object(triage_run.memory_mcp_client, "append_observation",
                              side_effect=store.append), \
            mock.patch.object(triage_run, "notify_email") as mail, \
            mock.patch.object(triage_run, "log", side_effect=logs.append), \
            mock.patch.object(triage_run.time, "sleep") as slp, \
            mock.patch.dict(os.environ, env):
        rc = triage_run.main()
    return rc, mail, calls, logs, slp, store



def events(store, kind):
    return [json.loads(c) for c in store.obs if json.loads(c)["event"] == kind]


class Main(unittest.TestCase):
    def test_cleared_item_sends_nothing(self):
        rc, mail, calls, logs, slp, store = run_main(
            ["RECHECK:\n" + TRANSIENT, "[demo/deploy/app-b/rollout] CLEARED"])
        self.assertEqual(rc, 0)
        mail.assert_not_called()
        slp.assert_called_once_with(900)
        self.assertIn("RE-CHECK", calls[1][0])
        self.assertIn("[demo/deploy/app-b/rollout]", calls[1][0])
        self.assertEqual(len(events(store, "flagged")), 1)
        self.assertEqual(len(events(store, "cleared")), 1)
        self.assertIn("TRIAGE_RESULT=cleared agent=test", logs)

    def test_still_present_is_mailed(self):
        _, mail, _, logs, _, store = run_main(
            ["RECHECK:\n" + TRANSIENT, "[demo/deploy/app-b/rollout] STILL PRESENT"])
        mail.assert_called_once()
        body = mail.call_args[0][1]
        self.assertTrue(body.startswith("- Deployment app-b"))   # no tag, no header
        self.assertNotIn("PROBLEM", body)
        self.assertNotIn("Still present", body)
        self.assertNotIn("demo/deploy/app-b/rollout", body)  # key stays internal
        self.assertEqual(len(events(store, "present")), 1)
        self.assertIn("TRIAGE_RESULT=sent agent=test", logs)

    def test_problem_and_present_go_in_one_flat_list(self):
        pkey = recheck.problem_items("PROBLEM:\n" + PROBLEM_ITEM)[0]["key"]
        _, mail, calls, _, slp, _ = run_main(
            ["PROBLEM:\n" + PROBLEM_ITEM + "\nRECHECK:\n" + TRANSIENT,
             "[%s] STILL PRESENT\n[demo/deploy/app-b/rollout] STILL PRESENT" % pkey])
        mail.assert_called_once()
        slp.assert_called_once()
        self.assertIn("[%s]" % pkey, calls[1][0])     # the PROBLEM item is re-asked too
        body = mail.call_args[0][1]
        self.assertNotIn("PROBLEM", body)
        self.assertNotIn("re-check:", body)
        self.assertNotIn("not re-confirmed", body)
        lines = body.splitlines()
        self.assertEqual(len(lines), 2)
        self.assertTrue(all(l.startswith("- ") for l in lines))
        self.assertIn("PVC 95% full", lines[0])
        self.assertIn("Deployment app-b", lines[1])

    def test_problem_item_is_rechecked_and_cleared(self):
        pkey = recheck.problem_items("PROBLEM:\n" + PROBLEM_ITEM)[0]["key"]
        _, mail, calls, logs, slp, store = run_main(
            ["PROBLEM:\n" + PROBLEM_ITEM, "[%s] CLEARED" % pkey])
        slp.assert_called_once_with(900)
        mail.assert_not_called()
        self.assertEqual(len(events(store, "cleared")), 1)
        self.assertIn("TRIAGE_RESULT=cleared agent=test", logs)

    def test_unanswered_problem_item_is_not_mailed(self):
        # Fail closed (2026-12-13): a PROBLEM item the re-check could not
        # answer waits for the next sweep; it is neither mailed nor recorded
        # as mailed, so the recurrence history stays honest.
        pkey = recheck.problem_items("PROBLEM:\n" + PROBLEM_ITEM)[0]["key"]
        _, mail, _, logs, _, store = run_main(["PROBLEM:\n" + PROBLEM_ITEM, "Let me look."])
        mail.assert_not_called()
        self.assertEqual(events(store, "mailed"), [])
        self.assertEqual(events(store, "present"), [])
        self.assertEqual([e["key"] for e in events(store, "inconclusive")], [pkey])
        self.assertIn("recheck: 1 inconclusive item(s) not mailed — the next "
                      "sweep covers a real problem", logs)
        self.assertIn("TRIAGE_RESULT=cleared agent=test", logs)

    def test_ungrounded_problem_recheck_reply_is_not_mailed(self):
        with mock.patch.object(triage_run, "is_ungrounded", side_effect=[False, True]):
            _, mail, _, _, _, store = run_main(
                ["PROBLEM:\n" + PROBLEM_ITEM, "[x] STILL PRESENT"])
        mail.assert_not_called()
        self.assertEqual(len(events(store, "inconclusive")), 1)

    def test_problem_tag_stripped_when_recheck_off(self):
        one = ("PROBLEM: demo/app-a backups failed three runs in a row. Proposed "
               "fix: check the backup target.")
        _, mail, _, _, slp, _ = run_main([one], delay="0")
        slp.assert_not_called()
        self.assertEqual(mail.call_args[0][1], one[len("PROBLEM: "):])

    def test_problem_still_sent_when_transient_clears(self):
        pkey = recheck.problem_items("PROBLEM:\n" + PROBLEM_ITEM)[0]["key"]
        _, mail, _, _, slp, _ = run_main(
            ["PROBLEM:\n" + PROBLEM_ITEM + "\nRECHECK:\n" + TRANSIENT,
             "[%s] STILL PRESENT\n[demo/deploy/app-b/rollout] CLEARED" % pkey])
        slp.assert_called_once()
        body = mail.call_args[0][1]
        self.assertIn("PVC 95% full", body)
        self.assertNotIn("app-b", body)

    def test_unanswered_recheck_is_silent(self):
        _, mail, _, logs, _, store = run_main(["RECHECK:\n" + TRANSIENT, "Let me look."])
        mail.assert_not_called()
        self.assertEqual(len(events(store, "inconclusive")), 1)
        self.assertTrue(any("inconclusive=1" in m for m in logs))

    def test_ungrounded_recheck_reply_is_inconclusive(self):
        with mock.patch.object(triage_run, "is_ungrounded", side_effect=[False, True]):
            _, mail, _, _, _, store = run_main(
                ["RECHECK:\n" + TRANSIENT, "[demo/deploy/app-b/rollout] STILL PRESENT"])
        mail.assert_not_called()
        self.assertEqual(len(events(store, "inconclusive")), 1)

    def _recurring_history(self, k):
        now = datetime.datetime.now(datetime.timezone.utc)
        return Store([
            recheck.event(k, "flagged", "r1", now - datetime.timedelta(hours=12)),
            recheck.event(k, "cleared", "r1", now - datetime.timedelta(hours=12)),
            recheck.event(k, "flagged", "r2", now - datetime.timedelta(hours=6)),
            recheck.event(k, "cleared", "r2", now - datetime.timedelta(hours=6))])

    def test_recurring_present_is_rechecked_then_mailed_with_marker(self):
        k = "demo/deploy/app-b/rollout"
        _, mail, calls, _, slp, store = run_main(
            ["RECHECK:\n" + TRANSIENT, "[%s] STILL PRESENT" % k],
            store=self._recurring_history(k))
        slp.assert_called_once_with(900)           # no bypass of the re-check
        self.assertEqual(len(calls), 2)
        self.assertIn("_(recurring: flagged 3+ times in 7 days)_",
                      mail.call_args[0][1])
        self.assertNotIn("Recurring (", mail.call_args[0][1])
        self.assertEqual(len(events(store, "recurrence")), 1)
        self.assertEqual(len(events(store, "present")), 1)

    def test_recurring_that_clears_is_not_mailed_but_recorded(self):
        k = "demo/deploy/app-b/rollout"
        _, mail, calls, logs, slp, store = run_main(
            ["RECHECK:\n" + TRANSIENT, "[%s] CLEARED" % k],
            store=self._recurring_history(k))
        mail.assert_not_called()
        slp.assert_called_once_with(900)
        self.assertEqual(len(events(store, "recurrence")), 1)
        # two seeded history events plus this run's
        self.assertEqual(len(events(store, "cleared")), 3)
        self.assertTrue(any("recurring=1" in m for m in logs))
        # The count is not reset, so it keeps counting toward the next sweep.
        hist = list(store.obs)
        self.assertEqual(recheck.prior_flags(hist, k, "next-run", 7), 3)

    def test_recurring_inconclusive_is_not_mailed(self):
        k = "demo/deploy/app-b/rollout"
        _, mail, _, logs, _, store = run_main(
            ["RECHECK:\n" + TRANSIENT, "Let me look."],
            store=self._recurring_history(k))
        mail.assert_not_called()
        self.assertEqual(len(events(store, "recurrence")), 1)
        self.assertEqual(len(events(store, "inconclusive")), 1)
        self.assertIn("recheck: 1 inconclusive item(s) not mailed — the next "
                      "sweep covers a real problem", logs)

    def test_recurring_problem_item_that_clears_is_not_mailed(self):
        pkey = recheck.problem_items("PROBLEM:\n" + PROBLEM_ITEM)[0]["key"]
        _, mail, _, _, slp, _ = run_main(
            ["PROBLEM:\n" + PROBLEM_ITEM, "[%s] CLEARED" % pkey],
            store=self._recurring_history(pkey))
        mail.assert_not_called()
        slp.assert_called_once()

    def test_recurring_present_marks_only_the_recurring_line(self):
        pkey = recheck.problem_items("PROBLEM:\n" + PROBLEM_ITEM)[0]["key"]
        _, mail, _, _, _, _ = run_main(
            ["PROBLEM:\n" + PROBLEM_ITEM + "\nRECHECK:\n" + TRANSIENT,
             "[%s] STILL PRESENT\n[demo/deploy/app-b/rollout] STILL PRESENT" % pkey],
            store=self._recurring_history(pkey))
        lines = mail.call_args[0][1].splitlines()
        self.assertEqual(len(lines), 2)
        self.assertIn("_(recurring:", lines[0])
        self.assertNotIn("recurring", lines[1])

    def test_empty_after_gate_run_sends_nothing(self):
        # A bare tag, no items: nothing attention-worthy, no mail, no recheck.
        _, mail, calls, logs, slp, _ = run_main(["PROBLEM:"])
        mail.assert_not_called()
        slp.assert_not_called()
        self.assertEqual(len(calls), 1)
        self.assertIn("PROBLEM body empty after strip — nothing actionable; "
                      "not notifying", logs)
        self.assertIn("TRIAGE_RESULT=allclear agent=test", logs)

    def test_empty_problem_body_with_items_log_is_accurate(self):
        _, mail, _, logs, _, _ = run_main(
            ["PROBLEM:\nRECHECK:\n" + TRANSIENT,
             "[demo/deploy/app-b/rollout] CLEARED"])
        mail.assert_not_called()
        self.assertIn("PROBLEM body empty after strip; 1 RECHECK item(s) still "
                      "go to re-check", logs)
        self.assertFalse(any("roster-only" in m for m in logs))

    def test_store_down_still_rechecks(self):
        _, mail, calls, logs, _, _ = run_main(
            ["RECHECK:\n" + TRANSIENT, "[demo/deploy/app-b/rollout] STILL PRESENT"],
            store=Store(fail=True))
        self.assertEqual(len(calls), 2)
        mail.assert_called_once()
        self.assertTrue(any("history unavailable" in m for m in logs))

    def test_zero_tool_calls_drops_recheck_items_too(self):
        _, mail, calls, logs, slp, _ = run_main(["RECHECK:\n" + TRANSIENT] * 2,
                                                tool_calls=0)
        mail.assert_not_called()
        slp.assert_not_called()
        self.assertIn("TRIAGE_RESULT=ungrounded agent=test", logs)

    def test_disabled_leaves_contract_and_gate_unchanged(self):
        _, mail, calls, _, slp, _ = run_main(
            ["PROBLEM:\n" + PROBLEM_ITEM + "\nRECHECK:\n" + TRANSIENT], delay="0")
        self.assertNotIn("TRANSIENT ITEMS", calls[0][0])
        slp.assert_not_called()
        self.assertIn("Deployment app-b", mail.call_args[0][1])

    def test_enabled_contract_mentions_recheck(self):
        _, _, calls, _, _, _ = run_main(["ALL CLEAR"])
        self.assertIn("TRANSIENT ITEMS", calls[0][0])



# 2026-12-12 06:45 ET network sweep (keys invented): the agent wrote each claim
# twice. The verifiers dropped the PROBLEM copies; the RECHECK copies were
# re-asked and mailed at 07:01. Both claims were false (CT/NAT pressure 10%,
# zero insertion drops; every node >= 12 received routes over 6h).
NET_1212 = (
    "PROBLEM:\n"
    "- Cilium flow table at 65,535/65,535 per node — confirm whether "
    "bpf-map-dynamic-size-ratio governs the cap.\n"
    "- worker7 BGP peer received 0 routes from the gateway.\n"
    "RECHECK:\n"
    "- [cilium/flow-table] Cilium flow table utilization — monitor if it "
    "stabilizes after capacity is adjusted.\n"
    "- [bgp/worker7/routes] worker7 BGP received routes — check if routes "
    "start populating within hours.")
NODES = ["master1", "master2", "master3", "worker1", "worker2", "worker3",
         "worker4", "worker5", "worker6", "worker7", "spark"]


def run_net(reply_2, worker7_routes=14.0, pressure=0.1):
    def maps(_url, expr):
        return [pressure] if "pressure" in expr else [0.0]

    def routes(_url, _expr):
        return [({"node": n + ".example.test"},
                 worker7_routes if n == "worker7" else 14.0) for n in NODES]

    env = {"CILIUM_VERIFY_FLOWS": "true", "CILIUM_VERIFY_BGP_ROUTES": "true"}
    with mock.patch.object(triage_run.cilium_verify, "_query", side_effect=maps), \
            mock.patch.object(triage_run.cilium_verify, "_query_series",
                              side_effect=routes), \
            mock.patch.dict(os.environ, env):
        return run_main([NET_1212, reply_2], prom={"unused": []})


class RecheckGatedBeforeWait(unittest.TestCase):
    def test_1212_disproved_items_not_rechecked_or_mailed(self):
        _, mail, calls, logs, slp, store = run_net(
            "[cilium/flow-table] STILL PRESENT\n[bgp/worker7/routes] STILL PRESENT")
        mail.assert_not_called()
        slp.assert_not_called()
        self.assertEqual(len(calls), 1)            # no re-check agent call
        self.assertEqual(events(store, "flagged"), [])
        self.assertIn("recheck: dropped 2 RECHECK item(s) before the wait — "
                      "contradicted by cilium-verify", logs)
        self.assertFalse(any("cilium/flow-table" in m or "bgp/worker7" in m
                             for m in logs))
        self.assertIn("TRIAGE_RESULT=allclear agent=test", logs)

    def test_real_zero_routes_still_rechecked_and_mailed(self):
        pkey = recheck.problem_items(
            "PROBLEM:\n- worker7 BGP peer received 0 routes from the gateway.")[0]["key"]
        _, mail, calls, _, slp, _ = run_net(
            "[bgp/worker7/routes] STILL PRESENT\n[%s] STILL PRESENT" % pkey,
            worker7_routes=0.0)
        slp.assert_called_once_with(900)
        self.assertIn("[bgp/worker7/routes]", calls[1][0])
        self.assertNotIn("[cilium/flow-table]", calls[1][0])
        body = mail.call_args[0][1]
        self.assertIn("worker7 BGP received 0 routes", body.replace("peer ", ""))
        self.assertNotIn("flow table", body)

    def test_real_map_pressure_keeps_flow_items(self):
        _, mail, calls, _, slp, _ = run_net(
            "[cilium/flow-table] STILL PRESENT", pressure=0.95)
        slp.assert_called_once()
        self.assertIn("[cilium/flow-table]", calls[1][0])
        self.assertIn("flow table", mail.call_args[0][1])

    def test_only_cilium_verifiers_run_before_wait(self):
        # Instant-state gates (pending alerts, HA entity state) and the
        # length floor stay after the wait: a short or flapping item must
        # still be re-checked (warden 2026-12-12).
        items = [recheck._item("[demo/deploy/a/rollout] OOMKilled")]
        env = {"CILIUM_VERIFY_FLOWS": "true", "CILIUM_VERIFY_BGP_ROUTES": "true",
               "OBS_VERIFY": "true", "HA_VERIFY": "true"}
        with mock.patch.object(triage_run, "gate_body",
                               side_effect=AssertionError("full gate ran")), \
                mock.patch.object(triage_run.cilium_verify, "_query",
                                  return_value=[0.0]), \
                mock.patch.dict(os.environ, env):
            self.assertEqual(triage_run.gate_recheck_items(items), items)

    def test_verifiers_off_is_noop(self):
        items = [recheck._item("[cilium/flow-table] Cilium flow table "
                               "utilization — monitor it.")]
        with mock.patch.dict(os.environ, {"CILIUM_VERIFY_FLOWS": "",
                                          "CILIUM_VERIFY_BGP_ROUTES": ""}):
            self.assertEqual(triage_run.gate_recheck_items(items), items)

    def test_unrelated_recheck_item_unaffected(self):
        _, mail, calls, _, slp, _ = run_main(
            ["RECHECK:\n" + TRANSIENT, "[demo/deploy/app-b/rollout] STILL PRESENT"])
        slp.assert_called_once()
        self.assertIn("Deployment app-b", mail.call_args[0][1])


HA_LAMP = "light.demo_lamp"


def ha_render(state, changed):
    return lambda ids: [{"id": i, "exists": True, "state": state,
                         "last_changed": changed, "has_device": False,
                         "battery_any": False, "battery_ok": False,
                         "live_siblings": 0} for i in ids]


class HaRecheck(unittest.TestCase):
    BODY = "PROBLEM:\n- %s is unavailable; check its power." % HA_LAMP

    def _run(self, state, changed, replies):
        # The pre-wait gate sees the entity down; the re-check sees `state`.
        renders = [ha_render("unavailable", "2026-01-01T00:00:00+00:00"),
                   ha_render(state, changed)]
        env = {"HA_VERIFY": "true", "HA_TOKEN": "x"}
        with mock.patch.object(triage_run.ha_verify, "_render",
                               side_effect=lambda ids: renders.pop(0)(ids)), \
                mock.patch.dict(os.environ, env):
            return run_main(replies)

    def test_still_down_answered_from_ha_without_agent(self):
        _, mail, calls, logs, _, _ = self._run("unavailable",
                                               "2026-01-01T00:00:00+00:00", [self.BODY])
        self.assertEqual(len(calls), 1)                  # no re-ask
        self.assertIn(HA_LAMP, mail.call_args[0][1])
        self.assertNotIn("not re-confirmed", mail.call_args[0][1])
        self.assertTrue(any("answered from live HA state" in m for m in logs))

    def test_recovered_answered_from_ha_without_agent(self):
        _, mail, calls, _, _, store = self._run("on", "2099-01-01T00:00:00+00:00",
                                                [self.BODY])
        self.assertEqual(len(calls), 1)
        mail.assert_not_called()
        self.assertEqual(len(events(store, "cleared")), 1)


ALERT_ITEM = ("- demo-db/ArchiveStalled-app-c: WAL archiving failed once in the "
              "last hour; check the archiver.")
ALERT_PROBLEM = ("- demo-db/ArchiveStalled (app-c-2): archiving failed within the "
                 "hour. Fix: check the archiver plugin.")
SEEN = 'count(max_over_time(ALERTS{alertname="ArchiveStalled"}[6h]))'
FIRING = 'ALERTS{alertname="ArchiveStalled",alertstate="firing"}'


def q(table):
    return lambda expr: table.get(expr, [])


class AlertRecheck(unittest.TestCase):
    def test_alert_ref(self):
        self.assertEqual(recheck.alert_ref({"key": "auto-x", "desc":
                         "demo-db/ArchiveStalled-app-c: check it"}),
                         ("demo-db", "ArchiveStalled", "app-c"))
        self.assertEqual(recheck.alert_ref({"key": "demo-db/ArchiveStalled",
                                            "desc": "anything"}),
                         ("demo-db", "ArchiveStalled", None))
        self.assertEqual(recheck.alert_ref({"key": "auto-x", "desc":
                         "**demo-db/ArchiveStalled** (app-c-2): failed"}),
                         ("demo-db", "ArchiveStalled", None))
        self.assertIsNone(recheck.alert_ref({"key": "demo/deploy/app-b/rollout",
                                             "desc": "Deployment app-b mid-rollout"}))

    def test_verdicts(self):
        ref = ("demo-db", "ArchiveStalled", "app-c")
        self.assertIsNone(recheck.alert_verdict(ref, q({})))          # never an alert
        seen = {SEEN: [({}, 1.0)]}
        self.assertEqual(recheck.alert_verdict(ref, q(seen)), "cleared")
        other_ns = dict(seen, **{FIRING: [({"namespace": "elsewhere", "pod": "app-c-2"}, 1.0)]})
        self.assertEqual(recheck.alert_verdict(ref, q(other_ns)), "cleared")
        mine = dict(seen, **{FIRING: [({"namespace": "demo-db", "pod": "app-c-2"}, 1.0)]})
        self.assertEqual(recheck.alert_verdict(ref, q(mine)), "present")
        other_inst = dict(seen, **{FIRING: [({"namespace": "demo-db", "pod": "app-d-1"}, 1.0)]})
        self.assertIsNone(recheck.alert_verdict(ref, q(other_inst)))  # ask the agent
        self.assertEqual(recheck.alert_verdict(ref[:2] + (None,), q(other_inst)), "present")

    def test_item_verdict_finds_alert_in_description(self):
        seen = 'count(max_over_time(ALERTS{alertname="leaderChangesHigh"}[6h]))'
        firing = 'ALERTS{alertname="leaderChangesHigh",alertstate="firing"}'
        item = {"key": "demo-sys/store",
                "desc": "leaderChangesHigh firing after a blip; OOMKilled not seen. Fix: wait."}
        self.assertIsNone(recheck.item_verdict(item, q({})))          # no known alert
        self.assertEqual(recheck.item_verdict(item, q({seen: [({}, 1.0)]})), "cleared")
        self.assertEqual(recheck.item_verdict(item, q({
            seen: [({}, 1.0)], firing: [({"namespace": "demo-sys"}, 1.0)]})), "present")
        # Scoped to the key's namespace: the same alert elsewhere doesn't count.
        self.assertEqual(recheck.item_verdict(item, q({
            seen: [({}, 1.0)], firing: [({"namespace": "other"}, 1.0)]})), "cleared")
        # No namespace in the key: any namespace counts.
        self.assertEqual(recheck.item_verdict(dict(item, key="auto-x"), q({
            seen: [({}, 1.0)], firing: [({"namespace": "other"}, 1.0)]})), "present")

    def test_item_verdict_any_firing_alert_wins(self):
        item = {"key": "auto-x", "desc": "ArchiveStalled and BackupLagging both fired"}
        both = {SEEN: [({}, 1.0)],
                'count(max_over_time(ALERTS{alertname="BackupLagging"}[6h]))': [({}, 1.0)],
                'ALERTS{alertname="BackupLagging",alertstate="firing"}': [({}, 1.0)]}
        self.assertEqual(recheck.item_verdict(item, q(both)), "present")
        self.assertEqual(recheck.item_verdict(item, q({SEEN: [({}, 1.0)]})), "cleared")

    def test_component_keyed_alert_answered_without_agent(self):
        item = "- [demo-db/archiver] ArchiveStalled started firing 3m ago. Fix: wait."
        _, mail, calls, logs, _, store = run_main(
            ["RECHECK:\n" + item], prom={SEEN: [({}, 1.0)]})
        self.assertEqual(len(calls), 1)          # no re-ask
        mail.assert_not_called()
        self.assertEqual(len(events(store, "cleared")), 1)

    def test_drop_rechecked(self):
        items = [{"key": "auto-x", "desc": "demo-db/ArchiveStalled-app-c: check"}]
        body, n = recheck.drop_rechecked("PROBLEM:\n" + ALERT_PROBLEM + "\n" + PROBLEM_ITEM, items)
        self.assertEqual(n, 1)
        self.assertNotIn("ArchiveStalled", body)
        self.assertIn("PVC 95% full", body)
        body, n = recheck.drop_rechecked("PROBLEM:\n" + PROBLEM_ITEM, items)
        self.assertEqual(n, 0)
        # A different alert in the same namespace is not a duplicate.
        body, n = recheck.drop_rechecked("PROBLEM:\n- demo-db/ArchiveStalledLong: x", items)
        self.assertEqual(n, 0)

    def test_cleared_alert_answered_without_agent(self):
        _, mail, calls, logs, _, store = run_main(
            ["RECHECK:\n" + ALERT_ITEM], prom={SEEN: [({}, 1.0)]})
        self.assertEqual(len(calls), 1)          # no re-ask
        mail.assert_not_called()
        self.assertEqual(len(events(store, "cleared")), 1)
        self.assertTrue(any("answered from live alert state" in m for m in logs))

    def test_firing_alert_mailed_without_agent(self):
        prom = {SEEN: [({}, 1.0)],
                FIRING: [({"namespace": "demo-db", "pod": "app-c-2"}, 1.0)]}
        _, mail, calls, _, _, _ = run_main(["RECHECK:\n" + ALERT_ITEM], prom=prom)
        self.assertEqual(len(calls), 1)
        self.assertIn("ArchiveStalled-app-c", mail.call_args[0][1])

    def test_mixed_items_reask_only_non_alerts(self):
        _, mail, calls, _, _, store = run_main(
            ["RECHECK:\n" + ALERT_ITEM + "\n" + TRANSIENT,
             "[demo/deploy/app-b/rollout] CLEARED"], prom={SEEN: [({}, 1.0)]})
        self.assertEqual(len(calls), 2)
        self.assertIn("demo/deploy/app-b/rollout", calls[1][0])
        self.assertNotIn("ArchiveStalled", calls[1][0])
        mail.assert_not_called()
        self.assertEqual(len(events(store, "cleared")), 2)

    def test_no_prom_url_reasks_alert_items(self):
        _, _, calls, _, _, _ = run_main(["RECHECK:\n" + ALERT_ITEM, "nothing"])
        self.assertEqual(len(calls), 2)

    def test_alert_in_problem_and_recheck_not_mailed_when_cleared(self):
        _, mail, _, logs, _, _ = run_main(
            ["PROBLEM:\n" + ALERT_PROBLEM + "\nRECHECK:\n" + ALERT_ITEM],
            prom={SEEN: [({}, 1.0)]})
        mail.assert_not_called()
        self.assertTrue(any("also listed under RECHECK" in m for m in logs))

    def test_failed_reask_is_inconclusive_even_with_verdict_text(self):
        _, mail, _, _, _, store = run_main(
            ["RECHECK:\n" + TRANSIENT, "[demo/deploy/app-b/rollout] STILL PRESENT"],
            states=["completed", "failed"])
        mail.assert_not_called()
        self.assertEqual(len(events(store, "inconclusive")), 1)


if __name__ == "__main__":
    unittest.main()


# A deliberately removed disk keeps SmartDeviceDisappeared firing for 3 days.
# Rob silenced it, and both triage crons still mailed it (2026-12-17): the
# recheck read Prometheus ALERTS, which never reflects silences. Bodies follow
# those two mails; host and serial are placeholders.
SMART_SEEN = 'count(max_over_time(ALERTS{alertname="SmartDeviceDisappeared"}[6h]))'
SMART_FIRING = 'ALERTS{alertname="SmartDeviceDisappeared",alertstate="firing"}'
SMART_LABELS = {"alertname": "SmartDeviceDisappeared", "device": "nvme0",
                "instance": "node-a.example", "serial_number": "000111"}
SMART_PROM = {SMART_SEEN: [({}, 1.0)], SMART_FIRING: [(SMART_LABELS, 1.0)]}
INFRA_MAIL = ("PROBLEM:\n- `SmartDeviceDisappeared` alert firing for nvme0 on "
              "node-a (1TB NVMe). Propose: read full smartctl output on node-a "
              "to verify the device is physically present and healthy; if "
              "absent, investigate the PCIe slot.")
OBS_MAIL = ("PROBLEM:\n- **SmartDeviceDisappeared** — NVMe device nvme0 "
            "(serial 000111) on node-a has disappeared. Next step: physical "
            "inspection of node-a, confirm SMART data via smartctl -a.")


class SilenceAwareRecheck(unittest.TestCase):
    REF = ("demo-db", "ArchiveStalled", "app-c")
    MINE = {SEEN: [({}, 1.0)],
            FIRING: [({"namespace": "demo-db", "pod": "app-c-2"}, 1.0)]}

    def test_all_firing_instances_suppressed_is_silenced(self):
        self.assertEqual(recheck.alert_verdict(
            self.REF, q(self.MINE), lambda _n: []), "silenced")

    def test_lookup_failure_keeps_alerts_verdict(self):
        self.assertEqual(recheck.alert_verdict(
            self.REF, q(self.MINE), lambda _n: None), "present")
        self.assertEqual(recheck.alert_verdict(self.REF, q(self.MINE)), "present")

    def test_unsuppressed_instance_in_scope_is_present(self):
        live = lambda _n: [{"namespace": "demo-db", "pod": "app-c-2"}]  # noqa: E731
        self.assertEqual(recheck.alert_verdict(self.REF, q(self.MINE), live),
                         "present")

    def test_unsuppressed_instance_out_of_scope_does_not_count(self):
        # Another namespace, or another instance than the one named.
        other_ns = lambda _n: [{"namespace": "elsewhere", "pod": "app-c-2"}]  # noqa: E731
        self.assertEqual(recheck.alert_verdict(self.REF, q(self.MINE), other_ns),
                         "silenced")
        other_pod = lambda _n: [{"namespace": "demo-db", "pod": "app-d-1"}]  # noqa: E731
        self.assertEqual(recheck.alert_verdict(self.REF, q(self.MINE), other_pod),
                         "silenced")
        # With no instance named, any unsuppressed one in the namespace counts.
        self.assertEqual(recheck.alert_verdict(
            self.REF[:2] + (None,), q(self.MINE), other_pod), "present")

    def test_cleared_alert_never_asks_alertmanager(self):
        live = mock.Mock(return_value=[])
        self.assertEqual(recheck.alert_verdict(
            self.REF, q({SEEN: [({}, 1.0)]}), live), "cleared")
        live.assert_not_called()

    def test_item_verdict_mixes(self):
        item = {"key": "auto-x", "desc": "ArchiveStalled and BackupLagging both fired"}
        both = dict(self.MINE, **{
            'count(max_over_time(ALERTS{alertname="BackupLagging"}[6h]))': [({}, 1.0)],
            'ALERTS{alertname="BackupLagging",alertstate="firing"}': [({}, 1.0)]})
        silenced_all = lambda _n: []  # noqa: E731
        self.assertEqual(recheck.item_verdict(item, q(both), silenced_all), "silenced")
        one_live = lambda n: [{}] if n == "BackupLagging" else []  # noqa: E731
        self.assertEqual(recheck.item_verdict(item, q(both), one_live), "present")
        cleared_and_silenced = {SEEN: [({}, 1.0)],
                                'count(max_over_time(ALERTS{alertname="BackupLagging"}[6h]))': [({}, 1.0)],
                                'ALERTS{alertname="BackupLagging",alertstate="firing"}': [({}, 1.0)]}
        self.assertEqual(recheck.item_verdict(item, q(cleared_and_silenced),
                                              silenced_all), "cleared")

    def test_silenced_mails_nothing_infra(self):
        _, mail, calls, logs, _, store = run_main(
            [INFRA_MAIL], prom=SMART_PROM, am={"SmartDeviceDisappeared": []})
        mail.assert_not_called()
        self.assertEqual(len(calls), 1)          # answered without a re-ask
        self.assertEqual(len(events(store, "silenced")), 1)
        self.assertTrue(any("silenced or inhibited in Alertmanager" in m for m in logs))
        self.assertTrue(any(m.startswith("RECHECK_RESULT") and "silenced=1" in m
                            for m in logs))
        self.assertIn("TRIAGE_RESULT=cleared agent=test", logs)

    def test_silenced_mails_nothing_observability(self):
        _, mail, _, _, _, _ = run_main(
            [OBS_MAIL], prom=SMART_PROM, am={"SmartDeviceDisappeared": []})
        mail.assert_not_called()

    def test_control_without_alertmanager_still_mails(self):
        # The pre-fix behaviour, kept when ALERTMANAGER_URL is unset.
        _, mail, _, _, _, _ = run_main([INFRA_MAIL], prom=SMART_PROM)
        mail.assert_called_once()

    def test_unsilenced_instance_still_mails(self):
        other = dict(SMART_LABELS, instance="node-b.example", serial_number="999")
        prom = {SMART_SEEN: [({}, 1.0)],
                SMART_FIRING: [(SMART_LABELS, 1.0), (other, 1.0)]}
        _, mail, _, _, _, store = run_main(
            [INFRA_MAIL], prom=prom, am={"SmartDeviceDisappeared": [other]})
        mail.assert_called_once()
        self.assertEqual(len(events(store, "present")), 1)

    def test_alertmanager_error_fails_open(self):
        _, mail, _, logs, _, _ = run_main(
            [INFRA_MAIL], prom=SMART_PROM,
            am={"SmartDeviceDisappeared": OSError("refused")})
        mail.assert_called_once()
        self.assertTrue(any("alertmanager query failed (OSError)" in m for m in logs))


class AlertmanagerActive(unittest.TestCase):
    def _call(self, payload):
        resp = mock.MagicMock()
        resp.__enter__.return_value.read.return_value = json.dumps(payload).encode()
        with mock.patch.object(triage_run.urllib.request, "urlopen",
                               return_value=resp) as op:
            out = triage_run._alertmanager_active("http://am", "SmartDeviceDisappeared")
        return out, op.call_args[0][0]

    def test_query_and_filter(self):
        out, url = self._call([
            {"labels": {"instance": "a"}, "status": {"state": "active"}},
            {"labels": {"instance": "b"}, "status": {"state": "suppressed"}},
            {"labels": {"instance": "c"}, "status": {"state": "unprocessed"}}])
        self.assertEqual(out, [{"instance": "a"}, {"instance": "c"}])
        self.assertTrue(url.startswith("http://am/api/v2/alerts?"))
        for part in ("active=true", "silenced=false", "inhibited=false",
                     "filter=alertname%3D%22SmartDeviceDisappeared%22"):
            self.assertIn(part, url)

    def test_bad_shape_raises(self):
        with self.assertRaises(ValueError):
            self._call({"error": "nope"})


UPS_OVERDUE = ("PROBLEM:\n- Small 1500VA UPS battery replacement overdue (label "
               "06/28/2025) — human-only: replace battery")


class InfraRecheck(unittest.TestCase):
    """A battery-due finding is re-checked from Prometheus, never re-asked:
    the 2026-12-20 manual run lost the true UPS 1500 finding to a CLEARED."""

    def _run(self, replies, **kw):
        import test_infra_verify
        series = test_infra_verify.dec20_series(**kw)
        with mock.patch.object(triage_run.infra_verify, "_series",
                               side_effect=lambda _u, e, _s: series(e)), \
                mock.patch.object(triage_run.infra_verify.cilium_verify, "_query",
                                  return_value=[]), \
                mock.patch.dict(os.environ, {"INFRA_VERIFY": "true"}):
            return run_main(replies, prom={"unused": []})

    def test_overdue_battery_mailed_without_reask(self):
        _, mail, calls, logs, _, _ = self._run([UPS_OVERDUE])
        self.assertEqual(len(calls), 1)  # the agent is never re-asked
        self.assertIn("1500VA UPS", mail.call_args[0][1])
        self.assertTrue(any("answered from live UPS battery state" in m for m in logs), logs)

    def test_off_when_infra_verify_is_off(self):
        self.assertIsNone(triage_run._infra_verdict({"desc": UPS_OVERDUE}))


class RecordSummary(unittest.TestCase):
    """2026-12-21: records held only keys (some opaque auto-<hash>), so the
    history could not be read back. With RECHECK_SUMMARY_CHARS set, each event
    carries a scrubbed summary and, for an auto key, a readable slug."""

    UNKEYED = ("PROBLEM:\n- Rack UPS battery capacity 99% at 10.0.0.7, runtime "
               "about 56 min; " + "x" * 300)

    def _run(self, replies, chars="200", **kw):
        with mock.patch.dict(os.environ, {"RECHECK_SUMMARY_CHARS": chars}):
            return run_main(replies, **kw)

    def test_off_by_default_records_are_unchanged(self):
        _, _, _, _, _, store = run_main(["RECHECK:\n" + TRANSIENT, "[x] CLEARED"])
        for rec in store.obs:
            self.assertEqual(set(json.loads(rec)), {"key", "event", "run", "at"})

    def test_summary_on_flagged_and_outcome_records(self):
        for verdict, kind in (("CLEARED", "cleared"), ("STILL PRESENT", "present")):
            _, _, _, _, _, store = self._run(
                ["RECHECK:\n" + TRANSIENT,
                 "[demo/deploy/app-b/rollout] " + verdict])
            for k in ("flagged", kind):
                (rec,) = events(store, k)
                self.assertTrue(rec["summary"].startswith("Deployment app-b has 1/2"))
                self.assertLessEqual(len(rec["summary"]), 200)
                self.assertEqual(rec["key"], "demo/deploy/app-b/rollout")
                self.assertNotIn("slug", rec)   # an explicit key is readable already

    def test_inconclusive_and_recurrence_records_carry_it_too(self):
        k = "demo/deploy/app-b/rollout"
        now = datetime.datetime.now(datetime.timezone.utc)
        hist = Store([recheck.event(k, "flagged", r, now - datetime.timedelta(hours=h))
                      for r, h in (("r1", 12), ("r2", 6))])
        _, _, _, _, _, store = self._run(["RECHECK:\n" + TRANSIENT, "Let me look."],
                                         store=hist)
        for kind in ("recurrence", "inconclusive"):
            self.assertIn("summary", events(store, kind)[-1], kind)

    def test_auto_key_gets_a_readable_slug_and_keeps_its_hash(self):
        item = recheck.problem_items(self.UNKEYED)[0]
        _, _, _, _, _, store = self._run([self.UNKEYED, "[%s] CLEARED" % item["key"]])
        for kind in ("flagged", "cleared"):
            (rec,) = events(store, kind)
            self.assertEqual(rec["key"], item["key"])      # matching key unchanged
            self.assertTrue(rec["key"].startswith("auto-"))
            self.assertEqual(rec["slug"], "rack-ups-battery-capacity-99-at")
            self.assertLessEqual(len(rec["summary"]), 200)

    def test_internal_addresses_are_scrubbed_from_the_summary(self):
        _, _, _, _, _, store = self._run([self.UNKEYED, "Let me look."])
        (rec,) = events(store, "flagged")
        self.assertIn("<internal-ip>", rec["summary"])
        self.assertNotIn("10.0.0", json.dumps(rec))

    def test_recurrence_counting_ignores_summary_and_slug(self):
        k = "auto-0123456789"
        now = datetime.datetime.now(datetime.timezone.utc)
        hist = [recheck.event(k, "flagged", r, now - datetime.timedelta(hours=h),
                              summary="x", slug="y")
                for r, h in (("r1", 12), ("r2", 6))]
        hist += [recheck.event(k, "flagged", "r0", now - datetime.timedelta(hours=20))]
        self.assertEqual(recheck.prior_flags(hist, k, "r3", 7), 3)

    def test_helpers(self):
        self.assertIsNone(recheck.summarize("abc", 0))
        self.assertEqual(recheck.summarize("- **a**  `b`\nc", 5), "a b c")
        self.assertEqual(recheck.summary_limit({"RECHECK_SUMMARY_CHARS": "bad"}), 0)
        self.assertEqual(recheck.summary_limit({}), 0)
        self.assertIsNone(recheck.slug("!!!"))
        self.assertLessEqual(len(recheck.slug("a" * 200)), recheck.MAX_SLUG)
