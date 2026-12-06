"""Tests for ledger_triage's strict output gate -- run:
    PYTHONPATH=. python3 -m unittest test_ledger_triage

All names below are invented placeholders. The "failing shape" fixtures mimic the
first manual run (bullets that lead with the document id and carry a title in
parentheses) without any real title.
"""
import os
import unittest
from unittest import mock

# Sibling test modules setdefault some of these at import (e.g. AGENT_NAME=test),
# so main() runs under an explicit env (ENV) rather than relying on setdefault.
ENV = {"AGENT_URL": "http://agent.test/mcp", "AGENT": "ledger", "AGENT_NAME": "ledger",
       "TITLE": "ledger inbox triage", "PROMPT": "triage",
       "PAPERLESS_URL": "https://paperless.example.test", "SCRUB_DOMAINS": "example.test"}
for _k, _v in ENV.items():
    os.environ.setdefault(_k, _v)

import ledger_triage as lt  # noqa: E402

BASE = "https://paperless.example.test"

_env_patch = mock.patch.dict(os.environ, ENV)


def setUpModule():
    _env_patch.start()


def tearDownModule():
    _env_patch.stop()

GOOD = ("796 | correspondent: Acme Dental | type: Invoice | tags: Health, Inbox"
        " | duplicate-of: none")


def run_main(reply, tool_calls=3, state="completed"):
    """Run main() with a canned agent reply; return (rc, notify_mock, logs)."""
    logs = []
    turn = {"session_id": "s", "task_id": "t"}
    with mock.patch.object(lt.a2a_client, "call_agent_detail",
                           return_value=(reply, state, turn)), \
         mock.patch.object(lt.a2a_client, "turn_tool_calls", return_value=tool_calls), \
         mock.patch.object(lt, "notify_email", return_value=200) as notify, \
         mock.patch.object(lt, "log", side_effect=logs.append), \
         mock.patch.object(lt.time, "sleep"), \
         mock.patch.dict(os.environ, ENV):
        rc = lt.main()
    return rc, notify, logs


class Parse(unittest.TestCase):
    def test_valid_line(self):
        rows, dropped, clear = lt.parse(GOOD)
        self.assertEqual(dropped, 0)
        self.assertFalse(clear)
        self.assertEqual(rows, [{"doc": 796, "corr": "Acme Dental", "type": "Invoice",
                                 "tags": ["Health", "Inbox"], "dup": None}])

    def test_keywords_and_bullet_prefix(self):
        rows, dropped, _ = lt.parse(
            "- 12 | correspondent: NEW | type: ok | tags: new | duplicate-of: 7")
        self.assertEqual(dropped, 0)
        self.assertEqual(rows[0]["corr"], "NEW")
        self.assertEqual(rows[0]["type"], "ok")
        self.assertEqual(rows[0]["tags"], "NEW")
        self.assertEqual(rows[0]["dup"], 7)

    def test_original_failing_shape_all_dropped(self):
        failing = "\n".join([
            "**Document 796** (Placeholder Provider Statement) same; remove **Inbox** tag only.",
            "- **Document 12** (Example Vendor Receipt): correspondent Example Vendor, "
            "type Receipt, tags Home.",
            "1. Document 44 (Sample Property Deed) duplicate of 45",
            "Here are my proposals for this week:",
        ])
        rows, dropped, clear = lt.parse(failing)
        self.assertEqual(rows, [])
        self.assertEqual(dropped, 4)
        self.assertFalse(clear)

    def test_title_in_parentheses_dropped(self):
        for line in (
            "796 (Some Title) | correspondent: Acme | type: Invoice | tags: ok | duplicate-of: none",
            "796 | correspondent: Acme (Some Title) | type: Invoice | tags: ok | duplicate-of: none",
            "796 | correspondent: Acme | type: Invoice [x] | tags: ok | duplicate-of: none",
        ):
            self.assertEqual(lt.parse(line)[0], [], line)

    def test_quote_colon_and_markup_dropped(self):
        for bad in ('"Acme Corp"', "Acme: Corp", "Acme*Corp", "Acme_Corp", "Acme`x`",
                    "Acme\\Corp", "Acme<b>", "[Acme](http://x)"):
            line = "5 | correspondent: %s | type: ok | tags: ok | duplicate-of: none" % bad
            self.assertEqual(lt.parse(line)[0], [], bad)

    def test_non_integer_ids_dropped(self):
        for line in (
            "abc | correspondent: ok | type: ok | tags: NEW | duplicate-of: none",
            "5 | correspondent: ok | type: ok | tags: NEW | duplicate-of: abc",
            "5 | correspondent: ok | type: ok | tags: NEW | duplicate-of: 5x",
        ):
            self.assertEqual(lt.parse(line)[0], [], line)

    def test_length_and_tag_limits(self):
        long = "A" * 41
        self.assertEqual(lt.parse(
            "5 | correspondent: %s | type: ok | tags: ok | duplicate-of: none" % long)[0], [])
        self.assertEqual(len(lt.parse(
            "5 | correspondent: %s | type: ok | tags: ok | duplicate-of: none" % ("A" * 40))[0]), 1)
        seven = ", ".join("t%d" % i for i in range(7))
        six = ", ".join("t%d" % i for i in range(6))
        self.assertEqual(lt.parse(
            "5 | correspondent: ok | type: ok | tags: %s | duplicate-of: none" % seven)[0], [])
        self.assertEqual(len(lt.parse(
            "5 | correspondent: ok | type: ok | tags: %s | duplicate-of: none" % six)[0]), 1)

    def test_extra_fields_or_trailing_text_dropped(self):
        self.assertEqual(lt.parse(GOOD + " | note: hello")[0], [])
        self.assertEqual(lt.parse(GOOD + " extra words")[0], [])

    def test_non_ascii_dropped(self):
        line = "5 | correspondent: Café | type: ok | tags: ok | duplicate-of: none"
        self.assertEqual(lt.parse(line)[0], [])
        line = "5 | correspondent: 文件 | type: ok | tags: ok | duplicate-of: none"
        self.assertEqual(lt.parse(line)[0], [])

    def test_duplicate_doc_ids_keep_first(self):
        rows, dropped, _ = lt.parse(GOOD + "\n" + GOOD.replace("Acme Dental", "Other Co"))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["corr"], "Acme Dental")
        self.assertEqual(dropped, 1)

    def test_scrub_drops_internal_ip_and_host_in_name_fields(self):
        for bad in ("192.168.255.254", "10.0.0.1", "db.cluster.local", "wiki.example.test",
                    "printer.lan"):
            line = "5 | correspondent: %s | type: ok | tags: ok | duplicate-of: none" % bad
            rows, dropped, _ = lt.parse(line)
            self.assertEqual((rows, dropped), ([], 1), bad)
        line = "5 | correspondent: ok | type: ok | tags: Home, 172.16.0.9 | duplicate-of: none"
        self.assertEqual(lt.parse(line)[0], [])


class Render(unittest.TestCase):
    def test_links_and_footer(self):
        rows, _, _ = lt.parse(
            "796 | correspondent: Acme Dental | type: ok | tags: Health | duplicate-of: 801")
        body = lt.render(rows, BASE)
        self.assertIn("[796](%s/documents/796/details)" % BASE, body)
        self.assertIn("duplicate of [801](%s/documents/801/details)" % BASE, body)
        self.assertIn("correspondent: Acme Dental", body)
        self.assertNotIn("type:", body)  # ok fields are omitted
        self.assertTrue(body.endswith(lt.FOOTER))

    def test_link_host_survives_even_though_it_is_a_scrubbed_domain(self):
        # sanity: the shared scrub WOULD rewrite this host...
        import scrub
        self.assertGreater(scrub.scrub(BASE)[1], 0)
        # ...but the rendered body (built after vetting, never re-scrubbed) keeps it.
        rows, _, _ = lt.parse(GOOD)
        self.assertIn("paperless.example.test/documents/796/details", lt.render(rows, BASE))

    def test_new_needed(self):
        rows, _, _ = lt.parse("3 | correspondent: NEW | type: NEW | tags: NEW | duplicate-of: none")
        body = lt.render(rows, BASE)
        self.assertIn("correspondent: new needed", body)
        self.assertIn("tags: new needed", body)

    def test_base_url_validation(self):
        with mock.patch.dict(os.environ, {"PAPERLESS_URL": "http://paperless.example.test"}):
            with self.assertRaises(ValueError):
                lt._base_url()
        with mock.patch.dict(os.environ, {"PAPERLESS_URL": "https://p.example.test/"}):
            self.assertEqual(lt._base_url(), "https://p.example.test")


class Main(unittest.TestCase):
    def test_valid_reply_sends_rendered_body_with_links(self):
        rc, notify, _ = run_main(GOOD + "\n12 | correspondent: ok | type: NEW | tags: ok | duplicate-of: 796")
        self.assertEqual(rc, 0)
        notify.assert_called_once()
        body = notify.call_args[0][3]
        self.assertIn("[796](%s/documents/796/details)" % BASE, body)
        self.assertIn("[12](%s/documents/12/details)" % BASE, body)
        self.assertIn("duplicate of [796](%s/documents/796/details)" % BASE, body)
        self.assertIn(lt.FOOTER, body)

    def test_internal_host_injected_in_name_never_reaches_email(self):
        reply = GOOD + "\n9 | correspondent: db.cluster.local | type: ok | tags: ok | duplicate-of: none"
        _, notify, _ = run_main(reply)
        body = notify.call_args[0][3]
        self.assertNotIn("cluster.local", body)
        self.assertNotIn("[9]", body)
        self.assertIn("[796]", body)

    def test_raw_agent_text_never_emailed_or_logged(self):
        reply = ("Here you go. Statement for Example Provider\n" + GOOD)
        _, notify, logs = run_main(reply)
        body = notify.call_args[0][3]
        self.assertNotIn("Example Provider", body)
        self.assertNotIn("Here you go", body)
        self.assertNotIn("Example Provider", "\n".join(logs))

    def test_all_clear_silent(self):
        rc, notify, logs = run_main("ALL CLEAR")
        self.assertEqual(rc, 0)
        notify.assert_not_called()
        self.assertIn("TRIAGE_RESULT=allclear agent=ledger", logs)

    def test_all_malformed_silent_and_logged(self):
        reply = "\n".join([
            "**Document 796** (Placeholder Title) same; remove **Inbox** tag only.",
            "- **Document 12** (Example Receipt): tags Home.",
            "Summary: nothing else.",
        ])
        rc, notify, logs = run_main(reply)
        self.assertEqual(rc, 0)
        notify.assert_not_called()
        self.assertIn("all 3 lines malformed - nothing sent", logs)
        self.assertNotIn("Placeholder Title", "\n".join(logs))
        self.assertIn("TRIAGE_RESULT=malformed agent=ledger", logs)

    def test_zero_tool_calls_silent(self):
        rc, notify, logs = run_main(GOOD, tool_calls=0)
        self.assertEqual(rc, 0)
        notify.assert_not_called()
        self.assertIn("TRIAGE_RESULT=ungrounded agent=ledger", logs)

    def test_unknown_tool_call_count_fails_open(self):
        _, notify, _ = run_main(GOOD, tool_calls=None)
        notify.assert_called_once()

    def test_line_cap(self):
        reply = "\n".join(
            "%d | correspondent: NEW | type: ok | tags: ok | duplicate-of: none" % i
            for i in range(1, 41))
        _, notify, _ = run_main(reply)
        body = notify.call_args[0][3]
        self.assertEqual(body.count("- Document ["), lt.MAX_LINES)
        self.assertIn("[25](", body)
        self.assertNotIn("[26](", body)

    def test_noop_lines_silent(self):
        reply = "4 | correspondent: ok | type: ok | tags: ok | duplicate-of: none"
        _, notify, _ = run_main(reply)
        notify.assert_not_called()

    def test_empty_reply_silent(self):
        rc, notify, _ = run_main("")
        self.assertEqual(rc, 0)
        notify.assert_not_called()

    def test_backend_error_exits_nonzero(self):
        with mock.patch.dict(os.environ, {"BACKEND_RETRY_SECONDS": "0"}):
            rc, notify, logs = run_main("", state="transport-error: boom")
        self.assertEqual(rc, 1)
        notify.assert_not_called()
        self.assertIn("TRIAGE_RESULT=error agent=ledger", logs)


if __name__ == "__main__":
    unittest.main()
