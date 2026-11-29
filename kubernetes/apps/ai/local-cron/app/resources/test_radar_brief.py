"""Tests for radar_brief.py's runner-side calendar splice -- run:
python3 -m unittest test_radar_brief (from this directory; stdlib only, also
collected by pytest). NOT shipped in the local-cron ConfigMap. Fixtures are
built from the 2026-11-29 brief, which dropped a Monday recurring event."""
import datetime
import json
import os
import unittest

os.environ.setdefault("AGENT_URL", "http://unused")
os.environ.setdefault("AGENT", "radar")

import radar_brief as rb  # noqa: E402

SUN = datetime.date(2026, 11, 29)
SUN_END = datetime.date(2026, 12, 6)
WED = datetime.date(2026, 12, 2)
WED_END = datetime.date(2026, 12, 6)

PT = "[Crusher] Standing appointment (12:00 PM)"
EVENTS = [
    {"id": "a", "start": "2026-11-30T12:00:00-05:00", "persona": "crusher", "summary": PT},
    {"id": "b", "start": "2026-12-04T12:00:00-05:00", "persona": "crusher", "summary": PT},
    {"id": "c", "start": "2026-12-07T12:00:00-05:00", "persona": "crusher", "summary": PT},
    {"id": "d", "start": "2026-12-21T12:00:00-05:00", "persona": "crusher", "summary": PT},
]

# The model's actual 2026-11-29 reply (after _clean), Friday line included.
MODEL_1129 = """### Today
Replace beast's failing quad-NVMe carrier card (PCIe bus errors; P4) · storage-operator, robert-action
Promote worker3 to control-plane/etcd voter (P3) · storage-operator

### This week
Friday — Standing appointment (12:00 PM) · calendar · crusher

### Open PRs awaiting you
No open PRs found."""


class CalendarLines(unittest.TestCase):
    def test_same_title_sessions_all_kept(self):
        today, week = rb.calendar_lines(EVENTS, SUN, SUN_END)
        self.assertEqual(today, [])
        self.assertEqual([d for d, _ in week], [datetime.date(2026, 11, 30), datetime.date(2026, 12, 4)])
        self.assertEqual(week[0][1], "Monday — Standing appointment (12:00 PM) · calendar · crusher")
        self.assertEqual(week[1][1], "Friday — Standing appointment (12:00 PM) · calendar · crusher")

    def test_today_event_gets_et_time(self):
        today, week = rb.calendar_lines(EVENTS, datetime.date(2026, 11, 30), SUN_END)
        self.assertEqual(today, ["12:00 ET — Standing appointment (12:00 PM) · calendar · crusher"])
        self.assertEqual(len(week), 1)

    def test_utc_start_converted_to_et_date(self):
        # 03:30 UTC Dec 1 is 22:30 ET Nov 30 -> Monday, not Tuesday.
        ev = [{"id": "x", "start": "2026-12-01T03:30:00Z", "persona": "-", "summary": "Late thing"}]
        _, week = rb.calendar_lines(ev, SUN, SUN_END)
        self.assertEqual(week, [(datetime.date(2026, 11, 30), "Monday — Late thing · calendar")])

    def test_all_day_and_persona_fallback(self):
        ev = [{"id": "y", "start": "2026-11-29", "persona": "vila", "summary": "Trash night"}]
        today, _ = rb.calendar_lines(ev, SUN, SUN_END)
        self.assertEqual(today, ["all day — Trash night · calendar · vila"])

    def test_sunday_brief_labels_next_sunday(self):
        ev = [{"id": "z", "start": "2026-12-06T09:00:00-05:00", "persona": "-", "summary": "X"}]
        _, week = rb.calendar_lines(ev, SUN, SUN_END)
        self.assertEqual(week[0][1], "next Sunday — X · calendar")


class Splice(unittest.TestCase):
    def test_1129_regression_monday_restored(self):
        today, week = rb.calendar_lines(EVENTS, SUN, SUN_END)
        out = rb.splice_calendar(MODEL_1129, SUN, SUN_END, today, week)
        wk = out.split("### This week")[1].split("###")[0].strip().splitlines()
        self.assertEqual(wk, [
            "Monday — Standing appointment (12:00 PM) · calendar · crusher",
            "Friday — Standing appointment (12:00 PM) · calendar · crusher",
        ])
        self.assertIn("### Open PRs awaiting you\nNo open PRs found.", out)
        self.assertEqual(out.count("Friday — Standing"), 1)

    def test_tasks_and_events_merge_chronologically(self):
        model = ("### Today\nfallback task · vila\n\n### This week\n"
                 "Thursday — Rotate key (P2) · cypher\nMonday — Swap disk (P3) · storage-operator")
        _, week = rb.calendar_lines(EVENTS, SUN, SUN_END)
        out = rb.splice_calendar(model, SUN, SUN_END, [], week)
        wk = out.split("### This week")[1].strip().splitlines()
        self.assertEqual([ln.split(" — ")[0] for ln in wk], ["Monday", "Monday", "Thursday", "Friday"])
        self.assertTrue(wk[0].startswith("Monday — Swap disk"))

    def test_creates_this_week_when_model_has_none(self):
        _, week = rb.calendar_lines(EVENTS, SUN, SUN_END)
        out = rb.splice_calendar("### Today\nsome task · vila", SUN, SUN_END, [], week)
        self.assertLess(out.index("### Today"), out.index("### This week"))
        self.assertIn("Monday — Standing", out)

    def test_calendar_only_week_section_removed_when_no_events(self):
        out = rb.splice_calendar(MODEL_1129, WED, WED_END, [], [])
        self.assertNotIn("### This week", out)
        self.assertNotIn("calendar", out)
        self.assertIn("### Open PRs", out)

    def test_today_events_follow_tasks(self):
        out = rb.splice_calendar("### Today\noverdue — X (P3) · vila\n\n### Open PRs awaiting you\nnone",
                                 SUN, SUN_END, ["12:00 ET — Appointment · calendar · crusher"], [])
        body = out.split("### Today")[1].split("###")[0].strip().splitlines()
        self.assertEqual(body, ["overdue — X (P3) · vila", "12:00 ET — Appointment · calendar · crusher"])

    def test_unreachable_note(self):
        out = rb.splice_calendar("### Today\ntask · vila", SUN, SUN_END, [], [], cal_ok=False)
        self.assertIn(rb._CANNED_CAL_UNREACHABLE, out)


class Tidy(unittest.TestCase):
    def test_nothing_due_line_dropped_when_events_added(self):
        model = ("### Today\ntask · vila\n\n### This week\nNothing due in 2026-11-30 through "
                 "2026-12-06 — all open tasks have no due date set.\n\n### Open PRs awaiting you\nnone")
        _, week = rb.calendar_lines(EVENTS, SUN, SUN_END)
        out = rb.splice_calendar(model, SUN, SUN_END, [], week)
        self.assertNotIn("Nothing due", out)
        wk = out.split("### This week")[1].split("###")[0].strip().splitlines()
        self.assertEqual([ln.split(" — ")[0] for ln in wk], ["Monday", "Friday"])

    def test_nothing_due_line_kept_without_events(self):
        model = "### Today\ntask · vila\n\n### This week\nNo tasks due this week."
        out = rb.splice_calendar(model, SUN, SUN_END, [], [])
        self.assertIn("No tasks due this week.", out)

    def test_fallback_capped_to_five(self):
        tasks = "\n".join("- Task %d (P%d) · vila" % (i, 4 - i // 3) for i in range(10))
        out = rb.cap_fallback("### Today\n" + tasks + "\n\n### Open PRs awaiting you\nnone")
        body = out.split("### Today")[1].split("###")[0].strip().splitlines()
        self.assertEqual(body, ["- Task %d (P%d) · vila" % (i, 4 - i // 3) for i in range(5)])
        self.assertIn("### Open PRs awaiting you\nnone", out)

    def test_due_and_overdue_never_capped(self):
        tasks = "\n".join("overdue — Task %d · vila" % i for i in range(8))
        text = "### Today\n" + tasks
        self.assertEqual(rb.cap_fallback(text), text)


class ResultShapes(unittest.TestCase):
    def test_structured_content(self):
        self.assertEqual(rb._events_from_result({"structuredContent": {"result": EVENTS}}), EVENTS)

    def test_text_per_item(self):
        res = {"content": [{"type": "text", "text": json.dumps(e)} for e in EVENTS]}
        self.assertEqual(rb._events_from_result(res), EVENTS)

    def test_text_whole_list(self):
        res = {"content": [{"type": "text", "text": json.dumps(EVENTS)}]}
        self.assertEqual(rb._events_from_result(res), EVENTS)


if __name__ == "__main__":
    unittest.main()
