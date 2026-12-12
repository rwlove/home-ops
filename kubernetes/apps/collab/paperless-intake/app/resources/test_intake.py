"""Unit tests for paperless-intake. Synthetic fixtures only: no real document,
person, value or id from any backend appears here. Stdlib only, offline."""
from __future__ import annotations

import copy
import datetime as dt
import os
import unittest
from unittest import mock

import intake

NAME, DOB = "Alex Example", "1980-01-02"
TODAY = dt.date(2026, 1, 1)

LAB_OCR = """ACME Reference Laboratory
Patient: EXAMPLE, ALEX    DOB: 01/02/1980
Collected: 03/04/2025 08:15
Comprehensive Panel    Test Code 123456
Test               Result  Flag  Units    Reference Interval
Glucose            105     H     mg/dL    70-99
Sodium             140           mmol/L   134-144
Widget Antibody    <1                     <1.0
"""

LAB_EXTRACTION = {
    "document_kind": "lab_report",
    "collection_date": "03/04/2025",
    "performing_lab": "ACME Reference Laboratory",
    "panels": [{
        "panel_name": "Comprehensive Panel",
        "test_code": "123456",
        "results": [
            {"test_name": "Glucose", "value": "105", "units": "mg/dL",
             "ref_range": "70-99", "flag": "H", "category": "chemistry"},
            {"test_name": "Sodium", "value": "140", "units": "mmol/L",
             "ref_range": "134-144", "flag": None, "category": "chemistry"},
            {"test_name": "Widget Antibody", "value": "<1", "units": None,
             "ref_range": "<1.0", "flag": None, "category": "immunology"},
        ],
    }],
}

FORM_OCR = """Telehealth Intake Form
Patient: EXAMPLE, ALEX    DOB: 01/02/1980
Do you smoke?        ☐ Yes  ☑ No
Glucose              105
"""

YES_NO_OCR = """Health Questionnaire
Patient: EXAMPLE, ALEX    DOB: 01/02/1980
Chest pain           Yes   No
Shortness of breath  Yes   No
Dizziness            Yes   No
Glucose              105
"""

ENV = {
    "MEDIKEEP_URL": "http://medikeep.invalid",
    "MEDIKEEP_USER": "u", "MEDIKEEP_PASS": "p",
    "PATIENT_NAME": NAME, "PATIENT_DOB": DOB,
    "MEDICAL_DOC_TYPE_IDS": "10,11",
    "MEDICAL_CORRESPONDENT_IDS": "20,21",
    "MEDICAL_LAB_CORRESPONDENT_IDS": "20",
}

LAB_DOC = {"id": 1, "document_type": 10, "correspondent": 20,
           "added": "2025-03-05T10:00:00+00:00"}


def lab_with_row(row: str) -> str:
    return LAB_OCR + row + "\n"


def extraction_with(result: dict) -> dict:
    ex = copy.deepcopy(LAB_EXTRACTION)
    ex["panels"][0]["results"].append(result)
    return ex


class FakePaperless:
    def __init__(self, content: dict[int, str]):
        self.content = content
        self.fetched: list[int] = []

    def get_content(self, doc_id: int) -> str:
        self.fetched.append(doc_id)
        return self.content.get(doc_id, "")

    def doc_link(self, doc_id: int) -> str:
        return "https://paperless.invalid/documents/%d/details" % doc_id


class FakeLLM:
    def __init__(self, reply=None, exc: Exception | None = None):
        self.reply, self.exc, self.calls = reply, exc, 0

    def chat_json(self, system: str, user: str) -> dict:
        self.calls += 1
        if self.exc:
            raise self.exc
        return copy.deepcopy(self.reply)


class FakeMedikeep(intake.MedikeepLabHandler):
    """Handler with an in-memory backend. Records every call; never deletes."""

    def __init__(self, env=None, paperless=None, *, corrupt_readback=False):
        super().__init__(dict(env or ENV), paperless or FakePaperless({}))
        self._ready = True
        self.calls: list[tuple[str, str]] = []
        self.store_results: list[dict] = []
        self.store_comps: dict[int, list[dict]] = {}
        self.store_files: dict[int, list[dict]] = {}
        self.corrupt_readback = corrupt_readback

    def _api(self, method, path, body=None):
        self.calls.append((method, path))
        assert method in ("GET", "POST", "PUT"), method
        if method == "POST" and path == "/lab-results/":
            row = dict(body, id=500 + len(self.store_results))
            self.store_results.append(row)
            return row
        if method == "POST" and path.endswith("/components/bulk"):
            lr = int(path.split("/")[3])
            self.store_comps[lr] = [dict(c) for c in body["components"]]
            return {"created": len(body["components"])}
        if method == "POST" and path.endswith("/link-paperless"):
            lr = int(path.split("/")[3])
            self.store_files.setdefault(lr, []).append(dict(body))
            return {"ok": True}
        if method == "GET" and path.startswith("/lab-test-components/patient/"):
            return []
        raise AssertionError("unexpected call %s %s" % (method, path))

    def _list(self, path):
        self.calls.append(("GET", path))
        if path.startswith("/lab-results/"):
            return [dict(r) for r in self.store_results]
        if path.startswith("/lab-test-components/lab-result/"):
            comps = [dict(c) for c in self.store_comps.get(int(path.split("/")[3]), [])]
            if self.corrupt_readback and comps:
                comps[0]["value"] = 999.0
            return comps
        if path.startswith("/entity-files/lab-result/"):
            return list(self.store_files.get(int(path.split("/")[3]), []))
        raise AssertionError("unexpected list %s" % path)


def make_cfg(**kw) -> intake.Config:
    base = dict(paperless_url="http://paperless.invalid", paperless_token="t",
                paperless_public_url="https://paperless.invalid", llm_url="http://llm.invalid",
                llm_model="strong", llm_timeout=5, notify_url="http://notify.invalid/send",
                notify_agent="ledger", dry_run=True, lookback_days=30, report_new_hours=26,
                max_docs_per_run=10, max_imports_per_run=3, max_ocr_chars=60000)
    base.update(kw)
    return intake.Config(**base)


def no_network(*a, **kw):
    raise AssertionError("network call attempted: %s %s" % (a[:2], kw.get("body")))


class NoNetworkCase(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(intake, "http_json", side_effect=no_network)
        p.start()
        self.addCleanup(p.stop)


# ---------------------------------------------------------------------------
# Verify gate
# ---------------------------------------------------------------------------

class VerifyGateTest(unittest.TestCase):
    def verify(self, ex, ocr):
        return intake.verify_lab(ex, ocr, NAME, DOB, today=TODAY)

    def test_verbatim_same_line_passes(self):
        self.assertEqual(self.verify(LAB_EXTRACTION, LAB_OCR), [])

    def test_mutated_ocr_value_rejects(self):
        mutated = LAB_OCR.replace("Glucose            105", "Glucose            106")
        fails = self.verify(LAB_EXTRACTION, mutated)
        self.assertEqual(len(fails), 1)
        self.assertIn("Glucose", fails[0])

    def test_mutated_extraction_value_rejects(self):
        ex = copy.deepcopy(LAB_EXTRACTION)
        ex["panels"][0]["results"][1]["value"] = "141"
        self.assertTrue(self.verify(ex, LAB_OCR))

    def test_value_on_another_line_rejects(self):
        # 140 is printed, but on the Sodium line, not the Glucose line.
        ex = copy.deepcopy(LAB_EXTRACTION)
        ex["panels"][0]["results"][0]["value"] = "140"
        ex["panels"][0]["results"][0]["flag"] = None
        self.assertTrue(self.verify(ex, LAB_OCR))

    def test_wrong_units_range_or_flag_rejects(self):
        for field, bad in (("units", "mmol/L"), ("ref_range", "70-100"), ("flag", "L")):
            ex = copy.deepcopy(LAB_EXTRACTION)
            ex["panels"][0]["results"][0][field] = bad
            self.assertTrue(self.verify(ex, LAB_OCR), field)

    def test_invented_test_name_rejects(self):
        ex = extraction_with({"test_name": "Potassium", "value": "4.1", "units": None,
                              "ref_range": None, "flag": None, "category": None})
        self.assertTrue(self.verify(ex, LAB_OCR))

    def test_collection_date_must_be_printed_and_sane(self):
        ex = copy.deepcopy(LAB_EXTRACTION)
        ex["collection_date"] = "03/05/2025"
        self.assertIn("collection date not printed in the document", self.verify(ex, LAB_OCR))
        future = LAB_OCR.replace("03/04/2025", "03/04/2027")
        ex["collection_date"] = "03/04/2027"
        self.assertIn("collection date out of range", self.verify(ex, future))

    def test_panel_name_and_lab_must_be_printed(self):
        ex = copy.deepcopy(LAB_EXTRACTION)
        ex["panels"][0]["panel_name"] = "Metabolic Panel"
        ex["performing_lab"] = "Other Lab"
        fails = self.verify(ex, LAB_OCR)
        self.assertIn("panel name not printed in the document", fails)
        self.assertIn("performing lab name not printed in the document", fails)

    def test_no_rows_rejects(self):
        ex = copy.deepcopy(LAB_EXTRACTION)
        ex["panels"][0]["results"] = []
        self.assertIn("no result rows extracted", self.verify(ex, LAB_OCR))

    def test_whitespace_is_the_only_normalization(self):
        spaced = LAB_OCR.replace("Glucose            105", "Glucose  \t105")
        self.assertEqual(self.verify(LAB_EXTRACTION, spaced), [])


class WrappedRowTest(unittest.TestCase):
    """OCR wraps a long row: name on one line, value/units/range on the next."""

    ROW = {"test_name": "Long Wrapped Analyte Name", "value": "42", "units": "mg/L",
           "ref_range": "5-100", "flag": None, "category": "chemistry"}

    def verify(self, rows: str, result: dict | None = None) -> list[str]:
        ex = extraction_with(dict(result or self.ROW))
        return intake.verify_lab(ex, lab_with_row(rows), NAME, DOB, today=TODAY)

    def test_continuation_line_passes(self):
        self.assertEqual(self.verify("Long Wrapped Analyte Name 07\n42 01 03/04/2025 mg/L 5-100"), [])

    def test_continuation_naming_another_test_rejects(self):
        fails = self.verify("Long Wrapped Analyte Name 07\n42 Sodium mg/L 5-100")
        self.assertTrue(any("Long Wrapped" in f for f in fails))

    def test_next_line_starting_with_a_word_is_not_a_continuation(self):
        fails = self.verify("Long Wrapped Analyte Name 07\nOther Thing 42 mg/L 5-100")
        self.assertTrue(any("Long Wrapped" in f for f in fails))

    def test_previous_line_is_never_used(self):
        fails = self.verify("42 01 03/04/2025 mg/L 5-100\nLong Wrapped Analyte Name 07")
        self.assertTrue(any("Long Wrapped" in f for f in fails))

    def test_only_one_following_line(self):
        fails = self.verify("Long Wrapped Analyte Name 07\n01 03/04/2025\n42 mg/L 5-100")
        self.assertTrue(any("Long Wrapped" in f for f in fails))

    def test_sign_mangled_continuation_rejects(self):
        r = dict(self.ROW, value="-42")
        for cont in ("−42 01 mg/L 5-100", "42 01 mg/L 5-100", "~42 01 mg/L 5-100"):
            with self.subTest(cont=cont):
                fails = self.verify("Long Wrapped Analyte Name 07\n" + cont, r)
                self.assertTrue(any("Long Wrapped" in f for f in fails))

    def test_mutated_continuation_value_rejects(self):
        fails = self.verify("Long Wrapped Analyte Name 07\n43 01 03/04/2025 mg/L 5-100")
        self.assertTrue(any("Long Wrapped" in f for f in fails))


class SignMangledRowTest(unittest.TestCase):
    """A garbled or dropped sign must REJECT the document, never be 'fixed'."""

    def verify_row(self, ocr_row: str, value: str) -> list[str]:
        ex = extraction_with({"test_name": "Base Excess", "value": value, "units": "mmol/L",
                              "ref_range": None, "flag": None, "category": "chemistry"})
        return intake.verify_lab(ex, lab_with_row(ocr_row), NAME, DOB, today=TODAY)

    def test_sign_mangled_row_is_rejected(self):
        cases = [
            ("Base Excess        −2.1          mmol/L", "2.1"),    # U+2212 minus, value unsigned
            ("Base Excess        −2.1          mmol/L", "-2.1"),   # U+2212 vs ASCII minus
            ("Base Excess        ~2.1           mmol/L", "2.1"),       # OCR turned "-" into "~"
            ("Base Excess        ~2.1           mmol/L", "-2.1"),
            ("Base Excess        -2.1           mmol/L", "2.1"),       # sign dropped by the model
            ("Base Excess        2.1            mmol/L", "-2.1"),      # sign invented by the model
            ("Base Excess        –2.1          mmol/L", "-2.1"),   # en dash in OCR
        ]
        for row, value in cases:
            with self.subTest(row=row, value=value):
                fails = self.verify_row(row, value)
                self.assertTrue(fails, "sign-mangled row was accepted")
                self.assertTrue(any("Base Excess" in f for f in fails))

    def test_matching_sign_passes(self):
        self.assertEqual(self.verify_row("Base Excess        -2.1           mmol/L", "-2.1"), [])

    def test_scanner_rejects_sign_mangled_document(self):
        ocr = lab_with_row("Base Excess        −2.1          mmol/L")
        ex = extraction_with({"test_name": "Base Excess", "value": "2.1", "units": "mmol/L",
                              "ref_range": None, "flag": None, "category": "chemistry"})
        h = FakeMedikeep(paperless=FakePaperless({1: ocr}))
        sc = intake.Scanner(make_cfg(dry_run=False), h.paperless, FakeLLM(ex), [h])
        outs, fault = sc.run([LAB_DOC])
        self.assertFalse(fault)
        self.assertEqual(outs[0].status, "rejected")
        self.assertEqual(h.calls, [], "a rejected document must write nothing")


class TokenTest(unittest.TestCase):
    def test_number_token_boundaries(self):
        self.assertTrue(intake.has_number_token("Glucose 5 mg/dL", "5"))
        self.assertTrue(intake.has_number_token("Glucose (5)", "5"))
        self.assertTrue(intake.has_number_token("Glucose: 5", "5"))
        self.assertFalse(intake.has_number_token("Glucose 150 mg/dL", "5"))
        self.assertFalse(intake.has_number_token("Glucose 150 mg/dL", "15"))
        self.assertFalse(intake.has_number_token("Glucose 5.2 mg/dL", "5"))
        self.assertFalse(intake.has_number_token("Titer <10", "<1"))
        self.assertFalse(intake.has_number_token("Glucose x5", "5"))
        self.assertFalse(intake.has_number_token("anything", ""))

    def test_word_token(self):
        self.assertTrue(intake.has_word_token("Glucose 105 H mg/dL", "H"))
        self.assertFalse(intake.has_word_token("HDL 50 mg/dL", "H"))


class PatientGateTest(unittest.TestCase):
    def test_pass(self):
        self.assertEqual(intake.patient_gate(LAB_OCR, NAME, DOB), [])

    def test_other_person_fails(self):
        other = LAB_OCR.replace("EXAMPLE, ALEX", "SAMPLE, JORDAN")
        self.assertIn("patient name not found in OCR", intake.patient_gate(other, NAME, DOB))

    def test_wrong_dob_fails(self):
        self.assertIn("patient DOB not found in OCR",
                      intake.patient_gate(LAB_OCR, NAME, "1980-02-01"))

    def test_fails_closed_when_unconfigured(self):
        self.assertTrue(intake.patient_gate(LAB_OCR, "", ""))
        self.assertTrue(intake.patient_gate(LAB_OCR, NAME, "01/02/1980"))

    def test_partial_name_token_does_not_match(self):
        # "Alexander" must not satisfy the token "alex".
        other = LAB_OCR.replace("EXAMPLE, ALEX", "EXAMPLE, ALEXANDER")
        self.assertTrue(intake.patient_gate(other, NAME, DOB))


# ---------------------------------------------------------------------------
# Form detection and routing gates (precheck, before any model call)
# ---------------------------------------------------------------------------

class FormMarkerTest(unittest.TestCase):
    def test_lab_report_has_no_markers(self):
        self.assertEqual(intake.form_markers(LAB_OCR), [])

    def test_checkbox_glyphs(self):
        self.assertIn("checkbox glyphs or boxes", intake.form_markers(FORM_OCR))

    def test_bracket_boxes(self):
        for box in ("[ ] Fasting", "[x] Fasting", "[X] Fasting", "[] Fasting", "( ) Fasting",
                    "(x) Fasting"):
            with self.subTest(box=box):
                self.assertTrue(intake.form_markers(LAB_OCR + box + "\n"))

    def test_yes_no_run(self):
        self.assertIn("run of yes/no option lines", intake.form_markers(YES_NO_OCR))

    def test_one_yes_no_line_is_not_a_form(self):
        self.assertEqual(intake.form_markers(LAB_OCR + "Fasting: Yes  No\n"), [])


class PrecheckTest(unittest.TestCase):
    def setUp(self):
        self.h = FakeMedikeep()

    def status(self, doc, ocr=LAB_OCR):
        try:
            self.h.precheck(doc, ocr)
        except intake.Unhandled as u:
            return u.status
        return "ok"

    def test_lab_report_from_lab_correspondent_passes(self):
        self.assertEqual(self.status(LAB_DOC), "ok")

    def test_checkbox_form_needs_manual(self):
        self.assertEqual(self.status(LAB_DOC, FORM_OCR), "needs-manual")

    def test_yes_no_form_needs_manual(self):
        self.assertEqual(self.status(LAB_DOC, YES_NO_OCR), "needs-manual")

    def test_non_lab_correspondent_needs_manual(self):
        self.assertEqual(self.status(dict(LAB_DOC, correspondent=21)), "needs-manual")

    def test_medical_type_unknown_correspondent_needs_triage(self):
        self.assertEqual(self.status(dict(LAB_DOC, correspondent=99)), "needs-triage")
        self.assertEqual(self.status(dict(LAB_DOC, correspondent=None)), "needs-triage")

    def test_manual_doc_type_needs_manual(self):
        h = FakeMedikeep(dict(ENV, MEDICAL_MANUAL_DOC_TYPE_IDS="11"))
        with self.assertRaises(intake.Unhandled) as cm:
            h.precheck(dict(LAB_DOC, document_type=11), LAB_OCR)
        self.assertEqual(cm.exception.status, "needs-manual")

    def test_lab_correspondents_unset_fails_closed(self):
        env = {k: v for k, v in ENV.items() if k != "MEDICAL_LAB_CORRESPONDENT_IDS"}
        h = FakeMedikeep(env)
        with self.assertRaises(intake.Unhandled) as cm:
            h.precheck(LAB_DOC, LAB_OCR)
        self.assertEqual(cm.exception.status, "needs-manual")

    def test_other_patient_rejected(self):
        other = LAB_OCR.replace("EXAMPLE, ALEX", "SAMPLE, JORDAN")
        self.assertEqual(self.status(LAB_DOC, other), "rejected")

    def test_generic_type_matches_only_via_correspondent(self):
        # A generic type (e.g. "Order") is left out of MEDICAL_DOC_TYPE_IDS.
        self.assertTrue(self.h.matches({"id": 2, "document_type": 25, "correspondent": 21}))
        self.assertFalse(self.h.matches({"id": 2, "document_type": 25, "correspondent": 99}))
        self.assertTrue(self.h.matches({"id": 2, "document_type": 10, "correspondent": 99}))


# ---------------------------------------------------------------------------
# Scanner core
# ---------------------------------------------------------------------------

class ScannerTest(NoNetworkCase):
    def scanner(self, content, llm=None, handler=None, **cfg):
        pl = FakePaperless(content)
        h = handler or FakeMedikeep(paperless=pl)
        h.paperless = pl
        llm = llm or FakeLLM(LAB_EXTRACTION)
        return intake.Scanner(make_cfg(**cfg), pl, llm, [h]), h, pl, llm

    def test_untyped_is_needs_triage_without_reading_content(self):
        sc, _, pl, llm = self.scanner({})
        outs, _ = sc.run([{"id": 3, "document_type": None, "correspondent": 20}])
        self.assertEqual(outs[0].status, "needs-triage")
        self.assertEqual((pl.fetched, llm.calls), ([], 0))

    def test_unclaimed_type_is_unowned(self):
        sc, _, pl, llm = self.scanner({})
        outs, _ = sc.run([{"id": 3, "document_type": 25, "correspondent": 99}])
        self.assertEqual(outs[0].status, "unowned")
        self.assertEqual((pl.fetched, llm.calls), ([], 0))

    def test_already_imported_is_skipped(self):
        sc, h, pl, llm = self.scanner({1: LAB_OCR})
        h.linked = {"1"}
        outs, _ = sc.run([LAB_DOC])
        self.assertEqual(outs[0].status, "already-imported")
        self.assertEqual((pl.fetched, llm.calls), ([], 0))

    def test_force_reprocesses_only_in_dry_run(self):
        sc, h, _, llm = self.scanner({1: LAB_OCR}, dry_run=True)
        h.linked = {"1"}
        outs, _ = sc.run([LAB_DOC], force=True)
        self.assertEqual(outs[0].status, "would-import")
        sc, h, _, _ = self.scanner({1: LAB_OCR}, dry_run=False)
        h.linked = {"1"}
        outs, _ = sc.run([LAB_DOC], force=True)
        self.assertEqual(outs[0].status, "already-imported")

    def test_dry_run_writes_nothing(self):
        sc, h, _, llm = self.scanner({1: LAB_OCR}, dry_run=True)
        outs, fault = sc.run([LAB_DOC])
        self.assertFalse(fault)
        self.assertEqual(outs[0].status, "would-import")
        self.assertEqual(h.calls, [])
        self.assertEqual(llm.calls, 1)
        self.assertTrue(any("Glucose: 105" in d for d in outs[0].detail))

    def test_form_is_needs_manual_before_any_model_call(self):
        sc, _, _, llm = self.scanner({1: FORM_OCR})
        outs, _ = sc.run([LAB_DOC])
        self.assertEqual(outs[0].status, "needs-manual")
        self.assertEqual(llm.calls, 0)

    def test_precheck_runs_before_the_extraction_cap(self):
        sc, _, _, llm = self.scanner({1: FORM_OCR, 2: LAB_OCR}, max_docs_per_run=0)
        outs, _ = sc.run([LAB_DOC, dict(LAB_DOC, id=2)])
        self.assertEqual([o.status for o in outs], ["needs-manual", "deferred"])
        self.assertEqual(outs[1].reason, "per-run extraction cap")
        self.assertEqual(llm.calls, 0)

    def test_import_cap(self):
        sc, _, _, llm = self.scanner({1: LAB_OCR, 2: LAB_OCR}, max_imports_per_run=1)
        outs, _ = sc.run([LAB_DOC, dict(LAB_DOC, id=2)])
        self.assertEqual([o.status for o in outs], ["would-import", "deferred"])
        self.assertEqual(outs[1].reason, "per-run import cap")
        self.assertEqual(llm.calls, 1)

    def test_llm_unavailable_stops_cleanly(self):
        llm = FakeLLM(exc=intake.LLMUnavailable("down"))
        sc, h, _, _ = self.scanner({1: LAB_OCR, 2: LAB_OCR}, llm=llm)
        outs, fault = sc.run([LAB_DOC, dict(LAB_DOC, id=2)])
        self.assertFalse(fault)
        self.assertEqual(len(outs), 1)
        self.assertEqual((outs[0].status, outs[0].reason), ("deferred", "model unavailable"))
        self.assertEqual(h.calls, [])

    def test_no_ocr_and_oversized_ocr_need_manual(self):
        sc, _, _, llm = self.scanner({1: "   ", 2: LAB_OCR}, max_ocr_chars=10)
        outs, _ = sc.run([LAB_DOC, dict(LAB_DOC, id=2)])
        self.assertEqual([o.status for o in outs], ["needs-manual", "needs-manual"])
        self.assertEqual(llm.calls, 0)

    def test_document_kinds(self):
        for kind, status in (("non_record", "out-of-scope"), ("order", "needs-manual"),
                             ("visit_note", "needs-manual")):
            with self.subTest(kind=kind):
                sc, _, _, _ = self.scanner({1: LAB_OCR},
                                           llm=FakeLLM(dict(LAB_EXTRACTION, document_kind=kind)))
                outs, _ = sc.run([LAB_DOC])
                self.assertEqual(outs[0].status, status)

    def test_schema_failure_rejects(self):
        sc, _, _, _ = self.scanner({1: LAB_OCR}, llm=FakeLLM({"panels": "nope"}))
        outs, _ = sc.run([LAB_DOC])
        self.assertEqual(outs[0].status, "rejected")


class WriteTest(NoNetworkCase):
    def run_live(self, handler, llm=None):
        handler.paperless = FakePaperless({1: LAB_OCR})
        sc = intake.Scanner(make_cfg(dry_run=False), handler.paperless,
                            llm or FakeLLM(LAB_EXTRACTION), [handler])
        return sc.run([LAB_DOC])

    def test_append_only_write_with_read_back(self):
        h = FakeMedikeep()
        outs, fault = self.run_live(h)
        self.assertFalse(fault)
        self.assertEqual(outs[0].status, "imported")
        methods = {m for m, _ in h.calls}
        self.assertNotIn("DELETE", methods)
        self.assertNotIn("PUT", methods)
        self.assertEqual(len(h.store_results), 1)
        lr = h.store_results[0]
        self.assertEqual(lr["completed_date"], "2025-03-04")
        self.assertEqual(lr["labs_result"], "abnormal")
        self.assertEqual(h.store_files[lr["id"]], [{"paperless_document_id": "1"}])
        comps = {c["test_name"]: c for c in h.store_comps[lr["id"]]}
        self.assertEqual((comps["Glucose"]["value"], comps["Glucose"]["status"]), (105.0, "high"))
        self.assertEqual(comps["Sodium"]["status"], "normal")
        self.assertEqual(comps["Widget Antibody"]["result_type"], "textual")
        self.assertIsNone(comps["Widget Antibody"]["value"])
        self.assertEqual(comps["Widget Antibody"]["textual_value"], "<1")
        self.assertIn("1", h.linked)

    def test_read_back_mismatch_is_a_fault(self):
        outs, fault = self.run_live(FakeMedikeep(corrupt_readback=True))
        self.assertTrue(fault)
        self.assertEqual(outs[-1].status, "error")

    def test_duplicate_panel_is_not_rewritten(self):
        h = FakeMedikeep()
        h.lab_results = [{"id": 7, "completed_date": "2025-03-04T00:00:00",
                          "test_code": "123456", "status": "completed"}]
        outs, _ = self.run_live(h)
        self.assertEqual(outs[0].status, "duplicate")
        self.assertEqual(h.calls, [])

    def test_ordered_placeholder_blocks_by_default(self):
        h = FakeMedikeep()
        h.lab_results = [{"id": 8, "status": "ordered", "test_code": "123456"}]
        outs, _ = self.run_live(h)
        self.assertEqual(outs[0].status, "needs-manual")
        self.assertEqual(h.calls, [])


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------

class HelperTest(unittest.TestCase):
    def test_flag_parsing(self):
        for raw, want in ((None, True), ("", True), ("  ", True), ("garbage", True),
                          ("false", False), ("0", False), ("No", False), ("OFF", False),
                          ("true", True), (" TRUE ", True), ("1", True)):
            env = {} if raw is None else {"DRY_RUN": raw}
            self.assertEqual(intake._flag("DRY_RUN", True, env), want, raw)
        self.assertFalse(intake._flag("X", False, {"X": ""}))

    def test_config_dry_run_defaults_on(self):
        base = {"PAPERLESS_URL": "http://p", "PAPERLESS_TOKEN": "t", "LLM_URL": "http://l"}
        for raw in (None, "", "maybe"):
            env = dict(base) if raw is None else dict(base, DRY_RUN=raw)
            with mock.patch.dict(os.environ, env, clear=True):
                self.assertTrue(intake.Config.from_env().dry_run, raw)
        with mock.patch.dict(os.environ, dict(base, DRY_RUN="false"), clear=True):
            self.assertFalse(intake.Config.from_env().dry_run)

    def test_ids(self):
        self.assertEqual(intake._ids("1, 2 3,,"), frozenset({1, 2, 3}))
        self.assertEqual(intake._ids(None), frozenset())

    def test_schema_validation(self):
        with self.assertRaises(ValueError):
            intake.validate_lab_schema({"panels": "x"})
        with self.assertRaises(ValueError):
            intake.validate_lab_schema({"panels": [{"results": [1]}]})
        with self.assertRaises(ValueError):
            intake.validate_lab_schema([])
        out = intake.validate_lab_schema({"document_kind": "lab_report", "panels": [
            {"panel_name": " A  B ", "results": [{"test_name": "T", "value": 5,
                                                  "category": "Bogus", "flag": "null"}]}]})
        r = out["panels"][0]["results"][0]
        self.assertEqual(out["panels"][0]["panel_name"], "A B")
        self.assertEqual((r["value"], r["category"], r["flag"]), ("5", None, None))

    def test_build_component(self):
        c = intake.build_component({"test_name": "T", "value": "<1", "units": None,
                                    "ref_range": "<1.0", "flag": None, "category": None}, 1)
        self.assertEqual((c["result_type"], c["value"], c["textual_value"]), ("textual", None, "<1"))
        c = intake.build_component({"test_name": "T", "value": "50", "units": "U/L",
                                    "ref_range": "10-40", "flag": None, "category": None}, 2)
        self.assertEqual((c["value"], c["status"], c["ref_range_min"], c["ref_range_max"]),
                         (50.0, "high", 10.0, 40.0))

    def test_parse_ref_range(self):
        self.assertEqual(intake.parse_ref_range("70-99"), (70.0, 99.0, None))
        self.assertEqual(intake.parse_ref_range("<200"), (None, 200.0, None))
        self.assertEqual(intake.parse_ref_range(">39"), (None, None, ">39"))
        self.assertEqual(intake.parse_ref_range(None), (None, None, None))

    def test_parse_printed_date(self):
        self.assertEqual(intake.parse_printed_date("03/04/2025 08:15"), dt.date(2025, 3, 4))
        self.assertEqual(intake.parse_printed_date("Sept 4, 2025"), dt.date(2025, 9, 4))
        self.assertIsNone(intake.parse_printed_date("sometime"))

    def test_first_json_object(self):
        txt = '<think>{"no": 1}</think>\n```json\n{"a": {"b": "}"}}\n```'
        self.assertEqual(intake.first_json_object(txt), {"a": {"b": "}"}})
        with self.assertRaises(ValueError):
            intake.first_json_object("nothing here")

    def test_http_error_never_carries_a_body(self):
        e = intake.HttpError("GET", "http://x.invalid/api/documents/1/?fields=content", 500)
        self.assertNotIn("content", str(e))


class EmailTest(unittest.TestCase):
    NOW = dt.datetime(2025, 3, 5, 12, 0, tzinfo=dt.timezone.utc)

    def render(self, outcomes, docs, **cfg):
        return intake.render_email(outcomes, docs, make_cfg(**cfg), self.NOW,
                                   FakePaperless({}))

    def test_nothing_new_sends_nothing(self):
        outs = [intake.Outcome(1, "medikeep", "already-imported"),
                intake.Outcome(2, "-", "unowned")]
        self.assertIsNone(self.render(outs, {1: LAB_DOC}))

    def test_old_attention_items_are_not_repeated(self):
        old = dict(LAB_DOC, added="2024-01-01T00:00:00+00:00")
        outs = [intake.Outcome(1, "medikeep", "rejected", "verify gate: 1 failure(s)")]
        self.assertIsNone(self.render(outs, {1: old}))
        self.assertIsNotNone(self.render(outs, {1: LAB_DOC}))

    def test_dry_run_body(self):
        outs = [intake.Outcome(1, "medikeep", "would-import", detail=["  - Glucose: 105"]),
                intake.Outcome(2, "-", "unowned")]
        body = self.render(outs, {1: LAB_DOC}, dry_run=True)
        self.assertIn("DRY-RUN (nothing written)", body)
        self.assertIn("## would-import (1)", body)
        self.assertIn("documents/1/details", body)
        self.assertIn('"unowned": 1', body)


if __name__ == "__main__":
    unittest.main()
