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
             prom=None):
    """Run triage_run.main() with canned agent replies (one per call). `prom`
    maps a PromQL expression to its result list (enables the alert path)."""
    store = store or Store()
    calls, logs = [], []

    def agent(_url, _agent, prompt, budget=0, message_id=""):
        calls.append((prompt, message_id))
        n = len(calls) - 1
        state = states[n] if states else "completed"
        return replies[n], state, {"session_id": "s", "task_id": "t"}

    env = {"RECHECK_DELAY_SECONDS": delay, "PROM_URL": "http://prom" if prom else ""}
    with mock.patch.object(triage_run.observability_verify, "_query",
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
        self.assertTrue(body.startswith("PROBLEM:"))
        self.assertIn("Still present after a 15-minute re-check:", body)
        self.assertIn("Deployment app-b", body)
        self.assertNotIn("demo/deploy/app-b/rollout", body)  # key stays internal
        self.assertEqual(len(events(store, "present")), 1)
        self.assertIn("TRIAGE_RESULT=sent agent=test", logs)

    def test_problem_and_present_go_in_one_mail(self):
        _, mail, _, _, _, _ = run_main(
            ["PROBLEM:\n" + PROBLEM_ITEM + "\nRECHECK:\n" + TRANSIENT,
             "[demo/deploy/app-b/rollout] STILL PRESENT"])
        mail.assert_called_once()
        body = mail.call_args[0][1]
        self.assertIn("PVC 95% full", body)
        self.assertIn("Deployment app-b", body)
        self.assertEqual(body.count("PROBLEM:"), 1)

    def test_problem_still_sent_when_transient_clears(self):
        _, mail, _, _, slp, _ = run_main(
            ["PROBLEM:\n" + PROBLEM_ITEM + "\nRECHECK:\n" + TRANSIENT,
             "[demo/deploy/app-b/rollout] CLEARED"])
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

    def test_third_flag_mails_as_recurring_without_waiting(self):
        k = "demo/deploy/app-b/rollout"
        now = datetime.datetime.now(datetime.timezone.utc)
        hist = [recheck.event(k, "flagged", "r1", now - datetime.timedelta(hours=12)),
                recheck.event(k, "cleared", "r1", now - datetime.timedelta(hours=12)),
                recheck.event(k, "flagged", "r2", now - datetime.timedelta(hours=6)),
                recheck.event(k, "cleared", "r2", now - datetime.timedelta(hours=6))]
        _, mail, calls, _, slp, store = run_main(["RECHECK:\n" + TRANSIENT],
                                                 store=Store(hist))
        slp.assert_not_called()
        self.assertEqual(len(calls), 1)
        self.assertIn("Recurring (flagged as transient 3+ times in 7 days):",
                      mail.call_args[0][1])
        self.assertEqual(len(events(store, "recurring")), 1)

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
