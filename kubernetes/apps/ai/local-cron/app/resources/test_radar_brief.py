"""Tests for radar_brief.py's runner-built brief (todo + calendar lines) --
run: python3 -m unittest test_radar_brief (from this directory; stdlib only,
also collected by pytest). NOT shipped in the local-cron ConfigMap. Fixtures
are built from the 2026-11-29 brief, which dropped a Monday recurring event,
and the 2026-12-02 brief, which missed every overdue todo and emailed a
malformed end marker. Titles are generic: this repo is public."""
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

class CalendarLines(unittest.TestCase):
    def test_same_title_sessions_all_kept(self):
        today, week = rb.calendar_lines(EVENTS, SUN, SUN_END)
        self.assertEqual(today, [])
        self.assertEqual([d for d, _ in week], [datetime.date(2026, 11, 30), datetime.date(2026, 12, 4)])
        self.assertEqual(week[0][1], "Standing appointment (12:00 PM) · calendar · crusher")
        self.assertEqual(week[1][1], "Standing appointment (12:00 PM) · calendar · crusher")

    def test_today_event_gets_et_time(self):
        today, week = rb.calendar_lines(EVENTS, datetime.date(2026, 11, 30), SUN_END)
        self.assertEqual(today, ["12:00 ET — Standing appointment (12:00 PM) · calendar · crusher"])
        self.assertEqual(len(week), 1)

    def test_utc_start_converted_to_et_date(self):
        # 03:30 UTC Dec 1 is 22:30 ET Nov 30 -> Monday, not Tuesday.
        ev = [{"id": "x", "start": "2026-12-01T03:30:00Z", "persona": "-", "summary": "Late thing"}]
        _, week = rb.calendar_lines(ev, SUN, SUN_END)
        self.assertEqual(week, [(datetime.date(2026, 11, 30), "Late thing · calendar")])

    def test_all_day_and_persona_fallback(self):
        ev = [{"id": "y", "start": "2026-11-29", "persona": "vila", "summary": "Trash night"}]
        today, _ = rb.calendar_lines(ev, SUN, SUN_END)
        self.assertEqual(today, ["all day — Trash night · calendar · vila"])

    def test_sunday_brief_keeps_coming_sunday(self):
        ev = [{"id": "z", "start": "2026-12-06T09:00:00-05:00", "persona": "-", "summary": "X"}]
        _, week = rb.calendar_lines(ev, SUN, SUN_END)
        self.assertEqual(week, [(datetime.date(2026, 12, 6), "X · calendar")])
        self.assertEqual(rb._day_heading(week[0][0]), "Sunday, Dec 6")


def task(tid, title, due=None, prio=0, labels=(), done=False, done_at=None):
    return {"id": tid, "title": title, "priority": prio, "done": done,
            "due_date": due or "0001-01-01T00:00:00Z",
            "done_at": done_at or "0001-01-01T00:00:00Z",
            "labels": [{"title": lb} for lb in labels]}


# Shaped like the 2026-12-02 backlog (titles generic): overdue work at mixed
# priorities, two items due in the Thu-Sun window, undated high-priority
# tasks that only belong in the fallback, and a done task.
TASKS = [
    task(2, "[storage-operator] Undated big job", prio=4, labels=["storage-operator", "robert-action"]),
    task(3, "Undated chore", prio=3, labels=["network-operator"]),
    task(103, "[ledger] Renew a document", "2026-11-23T14:00:00Z", 3, ["ledger"]),
    task(105, "[Crusher] Book an appointment", "2026-11-25T14:00:00Z", 3, ["crusher", "robert-action"]),
    task(117, "[storage-operator] Verify a cleanup", "2026-11-24T14:00:00Z", 1, ["storage-operator"]),
    task(150, "[network-operator] Late-evening check", "2026-11-24T02:00:00Z", 3, ["network-operator"]),
    task(155, "[observability-operator] Headroom check", "2026-11-29T14:00:00Z", 2, ["observability-operator"]),
    task(115, "[observability-operator] Fix a false alert", "2026-12-05T14:00:00Z", 2, ["observability-operator"]),
    task(168, "[tarantino] Read out a fix", "2026-12-06T14:00:00Z", 2, ["tarantino"]),
    task(147, "[cypher] Next-week item", "2026-12-12T14:00:00Z", 1, ["cypher"]),
    task(99, "[vila] Already done", "2026-11-20T14:00:00Z", 5, ["vila"], done=True,
         done_at="2026-11-25T15:00:00Z"),
]
THU = datetime.date(2026, 12, 3)


class TodoLines(unittest.TestCase):
    def test_1202_regression_overdue_listed_by_priority(self):
        today, week, fell_back = rb.todo_lines(TASKS, WED, WED_END)
        self.assertFalse(fell_back)
        self.assertEqual(today, [
            "overdue — Renew a document (P3) · ledger",
            "overdue — Late-evening check (P3) · network-operator",
            "overdue — Book an appointment (P3, robert-action) · crusher",
            "overdue — Headroom check (P2) · observability-operator",
            "overdue — Verify a cleanup (P1) · storage-operator",
        ])

    def test_week_window_and_labels(self):
        _, week, _ = rb.todo_lines(TASKS, WED, WED_END)
        self.assertEqual(week, [
            (datetime.date(2026, 12, 5), "Fix a false alert (P2) · observability-operator"),
            (datetime.date(2026, 12, 6), "Read out a fix (P2) · tarantino"),
        ])

    def test_due_today_leads_with_today(self):
        today, week, _ = rb.todo_lines(TASKS, datetime.date(2026, 12, 5), datetime.date(2026, 12, 6))
        self.assertIn("today — Fix a false alert (P2) · observability-operator", today)
        self.assertEqual([d for d, _ in week], [datetime.date(2026, 12, 6)])

    def test_utc_due_converted_to_et_date(self):
        # 02:00 UTC Nov 24 is 21:00 ET Nov 23: overdue on Nov 24, not due today.
        today, _, _ = rb.todo_lines([TASKS[5]], datetime.date(2026, 11, 24), datetime.date(2026, 11, 29))
        self.assertEqual(today, ["overdue — Late-evening check (P3) · network-operator"])

    def test_done_tasks_never_listed(self):
        today, week, _ = rb.todo_lines(TASKS, WED, WED_END)
        self.assertFalse(any("Already done" in ln for ln in today + [ln for _, ln in week]))

    def test_fallback_when_nothing_due(self):
        open_undue = [t for t in TASKS if t["id"] in (2, 3, 115, 147)]
        today, week, fell_back = rb.todo_lines(open_undue, WED, WED_END)
        self.assertTrue(fell_back)
        # Next-week P1 still ranks under the undated P4/P3; This-week tasks stay out.
        self.assertEqual(today, [
            "Undated big job (P4, robert-action) · storage-operator",
            "Undated chore (P3) · network-operator",
            "Next-week item (P1) · cypher",
        ])
        self.assertEqual(len(week), 1)

    def test_fallback_capped(self):
        many = [task(i, "Task %d" % i, prio=3, labels=["vila"]) for i in range(10)]
        today, _, _ = rb.todo_lines(many, WED, WED_END)
        self.assertEqual(today, ["Task %d (P3) · vila" % i for i in range(rb.FALLBACK_CAP)])

    def test_owner_from_label_when_title_untagged(self):
        t = task(1, "No tag here", "2026-11-30T14:00:00Z", 0, ["robert-action", "network-operator"])
        today, _, _ = rb.todo_lines([t], WED, WED_END)
        self.assertEqual(today, ["overdue — No tag here (robert-action) · network-operator"])

    def test_claim_label_is_not_the_owner(self):
        t = task(1, "Claimed", "2026-11-30T14:00:00Z", 2,
                 ["network-operator", "claimed-by:network-operator@nomad/591863a3"])
        today, _, _ = rb.todo_lines([t], WED, WED_END)
        self.assertEqual(today, ["overdue — Claimed (P2) · network-operator"])

    def test_no_owner_invented(self):
        today, _, _ = rb.todo_lines([task(1, "Orphan", "2026-11-30T14:00:00Z")], WED, WED_END)
        self.assertEqual(today, ["overdue — Orphan"])


class OverviewLinks(unittest.TestCase):
    URL = "https://obsidian-link.example.org/todos/504-call-the-clinic"

    def linked(self, title, desc):
        t = task(504, title, "2026-11-30T14:00:00Z", 2, ["crusher"])
        t["description"] = desc
        return rb.todo_lines([t], WED, WED_END)[0]

    def test_title_links_to_overview(self):
        desc = '<p>Call the clinic.</p><p>Overview: <a href="%s">open note</a></p>' % self.URL
        self.assertEqual(self.linked("[crusher] Call the clinic", desc),
                         ["overdue — [Call the clinic](%s) (P2) · crusher" % self.URL])

    def test_no_overview_no_link(self):
        self.assertEqual(self.linked("[crusher] Call the clinic", "plain text, https://example.org/x"),
                         ["overdue — Call the clinic (P2) · crusher"])

    def test_brackets_in_title_cannot_break_link(self):
        out = self.linked("[crusher] Fix [the] thing", "Overview: " + self.URL)
        self.assertEqual(out, ["overdue — [Fix (the) thing](%s) (P2) · crusher" % self.URL])

    def test_missing_description(self):
        t = task(1, "[crusher] No desc", "2026-11-30T14:00:00Z", 0, ["crusher"])
        self.assertEqual(rb.todo_lines([t], WED, WED_END)[0], ["overdue — No desc · crusher"])


class BuildBrief(unittest.TestCase):
    FOOTER = "### Open PRs awaiting you\n\n- PR #1 (CI state not available) — https://example/pull/1"

    def brief(self, today=WED, end=WED_END, tasks=TASKS, events=EVENTS, **kw):
        tt, wt, fb = rb.todo_lines(tasks, today, end)
        tc, wc = rb.calendar_lines(events, today, end)
        return rb.build_brief(tt, wt, tc, wc, self.FOOTER, fell_back=fb, **kw)

    def section(self, out, name):
        return out.split("### " + name)[1].split("###")[0].strip().splitlines()

    def test_1202_brief_shape(self):
        out = self.brief()
        self.assertEqual(self.section(out, "Friday, Dec 4"),
                         ["- Standing appointment (12:00 PM) · calendar · crusher"])
        self.assertEqual(self.section(out, "Saturday, Dec 5"),
                         ["- Fix a false alert (P2) · observability-operator"])
        self.assertEqual(self.section(out, "Sunday, Dec 6"), ["- Read out a fix (P2) · tarantino"])
        self.assertEqual(len(self.section(out, "Today")), 5)
        self.assertTrue(out.endswith(self.FOOTER))
        self.assertNotIn("This week", out)
        self.assertNotIn("**", out)
        heads = [ln for ln in out.splitlines() if ln.startswith("#")]
        self.assertEqual(heads[:4], ["### Today", "### Friday, Dec 4",
                                     "### Saturday, Dec 5", "### Sunday, Dec 6"])

    def test_tasks_before_events_same_day(self):
        ev = [{"id": "e", "start": "2026-12-05T08:00:00-05:00", "persona": "vila", "summary": "Visit"}]
        out = self.brief(events=ev)
        self.assertEqual(self.section(out, "Saturday, Dec 5"), [
            "- Fix a false alert (P2) · observability-operator",
            "- Visit · calendar · vila",
        ])

    def test_1129_same_title_events_both_kept(self):
        out = self.brief(today=SUN, end=SUN_END, tasks=[])
        for day in ("Monday, Nov 30", "Friday, Dec 4"):
            self.assertEqual(self.section(out, day),
                             ["- Standing appointment (12:00 PM) · calendar · crusher"])

    def test_today_events_follow_tasks(self):
        out = self.brief(today=datetime.date(2026, 11, 30), end=SUN_END)
        body = self.section(out, "Today")
        self.assertTrue(body[0].startswith("- overdue — "))
        self.assertEqual(body[-1], "- 12:00 ET — Standing appointment (12:00 PM) · calendar · crusher")

    def test_fallback_note(self):
        out = self.brief(tasks=[TASKS[0]], events=[])
        body = self.section(out, "Today")
        self.assertTrue(body[0].startswith("_Nothing due today or overdue"))
        self.assertEqual(body[-1], "- Undated big job (P4, robert-action) · storage-operator")
        self.assertEqual([ln for ln in out.splitlines() if ln.startswith("#")],
                         ["### Today", "### Open PRs awaiting you"])

    def test_nothing_at_all(self):
        out = rb.build_brief([], [], [], [], "", fell_back=True)
        self.assertEqual(out, "### Today\n_Nothing due today or overdue — top open tasks by priority:_")

    def test_unreachable_notes(self):
        out = rb.build_brief([], [], [], [], self.FOOTER, todos_ok=False, cal_ok=False)
        body = self.section(out, "Today")
        self.assertIn(rb._CANNED_TODOS_UNREACHABLE, body)
        self.assertIn(rb._CANNED_CAL_UNREACHABLE, body)


BADGES = {"crusher": "🩺", "ledger": "🗂️", "network-operator": "🌐", "vila": "🏡"}


class Badges(unittest.TestCase):
    def test_today_lines_lead_with_badge(self):
        today, week, _ = rb.todo_lines(TASKS, WED, WED_END, badges=BADGES)
        self.assertEqual(today[:3], [
            "🗂️ overdue — Renew a document (P3)",
            "🌐 overdue — Late-evening check (P3)",
            "🩺 overdue — Book an appointment (P3, robert-action)",
        ])
        # An owner with no badge keeps its trailing name.
        self.assertEqual(today[3], "overdue — Headroom check (P2) · observability-operator")
        self.assertEqual(week[1][1], "Read out a fix (P2) · tarantino")

    def test_ownerless_line_unmarked(self):
        today, _, _ = rb.todo_lines([task(1, "Orphan", "2026-11-30T14:00:00Z")], WED, WED_END,
                                    badges=BADGES)
        self.assertEqual(today, ["overdue — Orphan"])

    def test_fallback_lines_badged(self):
        today, _, _ = rb.todo_lines([TASKS[1]], WED, WED_END, badges=BADGES)
        self.assertEqual(today, ["🌐 Undated chore (P3)"])

    def test_calendar_lines_badged(self):
        today, week = rb.calendar_lines(EVENTS, datetime.date(2026, 11, 30), SUN_END, BADGES)
        self.assertEqual(today, ["🩺 12:00 ET — Standing appointment (12:00 PM) · calendar"])
        self.assertEqual(week[0][1], "🩺 Standing appointment (12:00 PM) · calendar")

    def test_legend_lists_only_badges_used(self):
        tt, wt, fb = rb.todo_lines(TASKS[2:4], WED, WED_END, badges=BADGES)
        out = rb.build_brief(tt, wt, [], [], "", fell_back=fb)
        self.assertEqual(rb.legend_line(out, BADGES), "_Key: 🩺 crusher · 🗂️ ledger_")

    def test_legend_ignores_badge_mid_line(self):
        self.assertEqual(rb.legend_line("- title mentions 🩺 once", BADGES), "")
        self.assertEqual(rb.legend_line("### Today\n- 🩺 a line", {}), "")

    def test_themes_fetch_failure_falls_back(self):
        self.assertEqual(rb.fetch_badges("http://127.0.0.1:9/themes"), {})


class ModelReply(unittest.TestCase):
    # The model's actual 2026-12-02 reply, titles genericized: a malformed
    # end marker, plus Today / This-week sections it no longer owns.
    RAW_1202 = """<<<DIGEST>>>
### Today

No tasks due today or overdue. Falling back to highest-priority open tasks.

- Undated big job (P4, robert-action) · storage-operator

### This week
No tasks with due dates in this week window.

### Open PRs awaiting you

- PR #16579 (CI state not available) — https://github.com/rwlove/home-ops/pull/16579
<<<END>>"""

    def test_1202_malformed_end_marker_stripped(self):
        out = rb._clean(self.RAW_1202)
        self.assertNotIn("END", out)
        self.assertNotIn("DIGEST", out)
        self.assertTrue(out.endswith("pull/16579"))

    def test_exact_markers_still_work(self):
        self.assertEqual(rb._clean("noise\n<<<DIGEST>>>\nbody\n<<<END>>>\ntrailer"), "body")

    def test_no_markers_strips_stray_marker_lines(self):
        self.assertEqual(rb._clean("Let me check.\nbody line\n<<END>>>"), "body line")

    def test_footer_keeps_only_pr_section(self):
        out = rb.model_footer(rb._clean(self.RAW_1202))
        self.assertEqual(out, "### Open PRs awaiting you\n\n"
                         "- PR #16579 (CI state not available) — https://github.com/rwlove/home-ops/pull/16579")

    def test_footer_drops_calendar_lines(self):
        out = rb.model_footer("### Open PRs awaiting you\n- PR #1\nFriday — X · calendar · crusher")
        self.assertEqual(out, "### Open PRs awaiting you\n- PR #1")

    def test_footer_empty_when_model_writes_only_todos(self):
        self.assertEqual(rb.model_footer("### Today\n- x · vila"), "")


class AwaitingReview(unittest.TestCase):
    def setUp(self):
        os.environ["REVIEW_SINCE"] = "2026-11-21T00:00:00Z"

    def tearDown(self):
        os.environ.pop("REVIEW_SINCE", None)

    def test_counts_unreviewed_completions(self):
        self.assertIn("review:** 1 (", rb.awaiting_review_line(TASKS))

    def test_reviewed_or_old_not_counted(self):
        reviewed = task(1, "x", done=True, done_at="2026-11-25T00:00:00Z", labels=["followup-reviewed"])
        old = task(2, "y", done=True, done_at="2026-11-01T00:00:00Z")
        self.assertEqual(rb.awaiting_review_line([reviewed, old]), "")

    def test_fetch_failed(self):
        self.assertEqual(rb.awaiting_review_line(None), "")


class ResultShapes(unittest.TestCase):
    def test_structured_content(self):
        self.assertEqual(rb._events_from_result({"structuredContent": {"result": EVENTS}}), EVENTS)

    def test_text_per_item(self):
        res = {"content": [{"type": "text", "text": json.dumps(e)} for e in EVENTS]}
        self.assertEqual(rb._events_from_result(res), EVENTS)

    def test_text_whole_list(self):
        res = {"content": [{"type": "text", "text": json.dumps(EVENTS)}]}
        self.assertEqual(rb._events_from_result(res), EVENTS)


class PrCiStateWiring(unittest.TestCase):
    """2026-12-08 brief: every PR read "CI state not available" although all
    checks passed. The agent only had github_list_pull_requests /
    github_search_pull_requests, which carry no CI data, and the one CI call
    that looks right (get_status) reads legacy commit statuses only. Captured
    (sanitized) live shapes for a PR with 28 passing Actions checks:"""

    GET_STATUS = {"state": "pending", "sha": "0" * 40, "total_count": 0, "statuses": []}
    GET_CHECK_RUNS = {"total_count": 2, "check_runs": [
        {"id": 1, "name": "lint", "status": "completed", "conclusion": "success"},
        {"id": 2, "name": "optional", "status": "completed", "conclusion": "skipped"},
    ]}
    AGENT = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         "..", "..", "..", "kagent", "app", "agent-radar.yaml")

    def test_get_status_is_blind_to_actions_checks(self):
        self.assertEqual(self.GET_STATUS["statuses"], [])
        self.assertEqual(self.GET_STATUS["state"], "pending")
        self.assertGreater(self.GET_CHECK_RUNS["total_count"], 0)

    def test_agent_can_read_check_runs(self):
        with open(self.AGENT) as f:
            manifest = f.read()
        self.assertIn("- github_pull_request_read", manifest)
        self.assertIn("get_check_runs", manifest)
        self.assertIn("Never use `get_status`", manifest)

    def test_contract_points_at_check_runs(self):
        self.assertIn("get_check_runs", rb.CONTRACT)
        self.assertNotIn("if the tool surfaces it", rb.CONTRACT)


if __name__ == "__main__":
    unittest.main()
