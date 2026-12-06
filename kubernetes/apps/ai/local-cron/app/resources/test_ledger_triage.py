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
       "PAPERLESS_URL": "https://paperless.example.test"}
for _k, _v in ENV.items():
    os.environ.setdefault(_k, _v)

import ledger_triage as lt  # noqa: E402

BASE = "https://paperless.example.test"

_env_patch = mock.patch.dict(os.environ, ENV)


def setUpModule():
    _env_patch.start()


def tearDownModule():
    _env_patch.stop()


GOOD = "796 | correspondent: fix | type: ok | tags: fix | duplicate-of: none"


def line(corr="ok", typ="ok", tags="ok", dup="none", doc="5"):
    return "%s | correspondent: %s | type: %s | tags: %s | duplicate-of: %s" % (
        doc, corr, typ, tags, dup)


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
        self.assertEqual(rows, [{"doc": 796, "corr": "fix", "type": "ok",
                                 "tags": "fix", "dup": None}])

    def test_fix_synonyms_case_and_bullet_prefix(self):
        for word in ("fix", "NEW", "needed", "Missing", "wrong", "change"):
            rows, dropped, _ = lt.parse("- " + line(corr=word, dup="7", doc="12"))
            self.assertEqual(dropped, 0, word)
            self.assertEqual(rows[0]["corr"], "fix", word)
            self.assertEqual(rows[0]["dup"], 7)
        self.assertEqual(lt.parse(line(typ="OK", dup="None"))[0][0]["type"], "ok")

    def test_any_name_in_a_field_drops_the_line(self):
        for name in ("Acme Dental", "Invoice", "Health, Inbox", "BMW", "fix Acme",
                     "ok.", "x.io/path", "new needed"):
            for kw in ("corr", "typ", "tags"):
                self.assertEqual(lt.parse(line(**{kw: name}))[0], [], (kw, name))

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

    def test_previous_name_grammar_dropped(self):
        # The first gate's grammar allowed short names; it must no longer pass.
        prev = ("796 | correspondent: Acme Dental | type: Invoice | tags: Health, Inbox"
                " | duplicate-of: none")
        self.assertEqual(lt.parse(prev), ([], 1, False))

    def test_title_and_markup_dropped(self):
        for bad in ("796 (Some Title) | correspondent: fix | type: ok | tags: ok | duplicate-of: none",
                    line(corr="fix (Acme)"), line(corr="[fix](http://x)"), line(corr='"fix"')):
            self.assertEqual(lt.parse(bad)[0], [], bad)

    def test_non_integer_ids_dropped(self):
        for bad in (line(doc="abc"), line(dup="abc"), line(dup="5x")):
            self.assertEqual(lt.parse(bad)[0], [], bad)

    def test_extra_fields_or_trailing_text_dropped(self):
        self.assertEqual(lt.parse(GOOD + " | note: hello")[0], [])
        self.assertEqual(lt.parse(GOOD + " extra words")[0], [])

    def test_non_ascii_dropped(self):
        self.assertEqual(lt.parse(line(corr="fíx"))[0], [])
        self.assertEqual(lt.parse(line(corr="文件"))[0], [])

    def test_duplicate_doc_ids_keep_first(self):
        rows, dropped, _ = lt.parse(GOOD + "\n" + GOOD.replace("type: ok", "type: fix"))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["type"], "ok")
        self.assertEqual(dropped, 1)


class Render(unittest.TestCase):
    def test_links_flags_and_footer(self):
        rows, _, _ = lt.parse(line(doc="796", corr="fix", tags="new", dup="801"))
        body = lt.render(rows, BASE)
        self.assertIn("[796](%s/documents/796/details)" % BASE, body)
        self.assertIn("possible duplicate of [801](%s/documents/801/details)" % BASE, body)
        self.assertIn("needs correspondent, tags", body)
        self.assertNotIn("type", body.split("\n")[2])  # ok fields are omitted
        self.assertTrue(body.endswith(lt.FOOTER))

    def test_duplicate_only(self):
        rows, _, _ = lt.parse(line(doc="9", dup="3"))
        body = lt.render(rows, BASE)
        self.assertIn("- Document [9](%s/documents/9/details) - possible duplicate of "
                      "[3](%s/documents/3/details)" % (BASE, BASE), body)
        self.assertNotIn("needs", body)

    def test_body_has_only_ids_fixed_words_and_links(self):
        rows, _, _ = lt.parse("\n".join([GOOD, line(doc="12", typ="missing", dup="796")]))
        body = lt.render(rows, BASE)
        stripped = body.replace(BASE, "").replace(lt.FOOTER, "")
        allowed = set("Paperless inbox documents that need filing one line per document"
                      "Document needs correspondent type tags possible duplicate of"
                      "/details[]()0123456789-,:; \n")
        self.assertEqual(set(stripped) - allowed, set())

    def test_link_host_survives_even_though_it_is_a_scrubbed_domain(self):
        import scrub
        with mock.patch.dict(os.environ, {"SCRUB_DOMAINS": "example.test"}):
            self.assertGreater(scrub.scrub(BASE)[1], 0)  # the shared scrub WOULD rewrite it
        rows, _, _ = lt.parse(GOOD)
        self.assertIn("paperless.example.test/documents/796/details", lt.render(rows, BASE))

    def test_base_url_validation(self):
        with mock.patch.dict(os.environ, {"PAPERLESS_URL": "http://paperless.example.test"}):
            with self.assertRaises(ValueError):
                lt._base_url()
        with mock.patch.dict(os.environ, {"PAPERLESS_URL": "https://p.example.test/"}):
            self.assertEqual(lt._base_url(), "https://p.example.test")


class Main(unittest.TestCase):
    def test_valid_reply_sends_rendered_body_with_links(self):
        rc, notify, _ = run_main(GOOD + "\n" + line(doc="12", typ="fix", dup="796"))
        self.assertEqual(rc, 0)
        notify.assert_called_once()
        body = notify.call_args[0][3]
        self.assertIn("[796](%s/documents/796/details)" % BASE, body)
        self.assertIn("[12](%s/documents/12/details)" % BASE, body)
        self.assertIn("possible duplicate of [796](%s/documents/796/details)" % BASE, body)
        self.assertIn(lt.FOOTER, body)

    def test_name_lines_never_reach_email(self):
        reply = GOOD + "\n" + line(doc="9", corr="Example Provider")
        _, notify, logs = run_main(reply)
        body = notify.call_args[0][3]
        self.assertNotIn("Example Provider", body)
        self.assertNotIn("[9]", body)
        self.assertIn("[796]", body)
        self.assertNotIn("Example Provider", "\n".join(logs))

    def test_raw_agent_text_never_emailed_or_logged(self):
        reply = "Here you go. Statement for Example Provider\n" + GOOD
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
        reply = "\n".join(line(doc=str(i), corr="fix") for i in range(1, 41))
        _, notify, _ = run_main(reply)
        body = notify.call_args[0][3]
        self.assertEqual(body.count("- Document ["), lt.MAX_LINES)
        self.assertIn("[25](", body)
        self.assertNotIn("[26](", body)

    def test_noop_lines_silent(self):
        _, notify, _ = run_main(line(doc="4"))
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
