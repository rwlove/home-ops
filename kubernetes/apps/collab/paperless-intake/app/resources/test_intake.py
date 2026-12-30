"""Unit tests for paperless-intake. Synthetic fixtures only: no real document,
person, value or id from any backend appears here. Stdlib only, offline."""
from __future__ import annotations

import copy
import datetime as dt
import json
import os
import tempfile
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
        if "/?patient_id=" in path:
            return []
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
        self.assertTrue(fails)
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

    def test_collection_date_must_sit_next_to_its_label(self):
        # Another printed date (received, reported) is not the collection date.
        msg = "collection date is not printed next to a Collected / Collection / Drawn label"
        three = LAB_OCR.replace("Collected: 03/04/2025 08:15", "Date Collected: 03/04/2025 "
                                "Date Received: 03/05/2025 Date Reported: 03/06/2025")
        received = LAB_OCR + "Received: 03/05/2025\n"
        for label, ocr, date, ok in (
                ("three-date line, received", three, "03/05/2025", False),
                ("three-date line, reported", three, "03/06/2025", False),
                ("separate received line", received, "03/05/2025", False),
                ("three-date line, collected", three, "03/04/2025", True),
                ("collection date label",
                 LAB_OCR.replace("Collected: ", "Collection Date: "), "03/04/2025", True),
                ("drawn on", LAB_OCR.replace("Collected: ", "Drawn on "), "03/04/2025", True)):
            with self.subTest(label=label):
                ex = copy.deepcopy(LAB_EXTRACTION)
                ex["collection_date"] = date
                fails = self.verify(ex, ocr)
                if ok:
                    self.assertNotIn(msg, fails)
                else:
                    self.assertIn(msg, fails)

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
        self.assertEqual(self.verify("Long Wrapped Analyte Name 07\n42 mg/L 5-100"), [])
        self.assertEqual(self.verify("Long Wrapped Analyte Name\n42 mg/L 5-100"), [])

    def test_continuation_with_extra_columns_rejects(self):
        # No "Previous" column in this table: nothing may sit between value and units.
        fails = self.verify("Long Wrapped Analyte Name 07\n42 01 03/04/2025 mg/L 5-100")
        self.assertTrue(any("Long Wrapped" in f for f in fails))

    def test_continuation_never_swallows_a_digit_led_test_row(self):
        r = dict(self.ROW, value="25", units="ng/mL", ref_range="30-100")
        fails = self.verify("Long Wrapped Analyte Name\n25 Hydroxy Widget 42 ng/mL 30-100", r)
        self.assertTrue(any("Long Wrapped" in f for f in fails))
        fails = self.verify("Long Wrapped Analyte Name\n25-OH Widget 42 ng/mL 30-100", r)
        self.assertTrue(any("Long Wrapped" in f for f in fails))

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

    def test_dropped_wrapped_row_is_caught_by_completeness(self):
        for rows in ("Long Wrapped Analyte Name 07\n42 mg/L 5-100",
                     "Long Wrapped Analyte Name\n42 01 03/04/2025 mg/L 5-100"):
            with self.subTest(rows=rows):
                fails = intake.verify_lab(copy.deepcopy(LAB_EXTRACTION), lab_with_row(rows),
                                          NAME, DOB, today=TODAY)
                self.assertTrue(any("not extracted" in f for f in fails), fails)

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


LABCORP_OCR = """ACME Reference Laboratory
Patient: EXAMPLE, ALEX    DOB: 01/02/1980
Collected: 03/04/2025 08:15
Comprehensive Panel    Test Code 123456
Test        Current Result and Flag   Previous Result and Date   Units    Reference Interval
Glucose 01         105   High          98   02/03/2024         mg/dL    70-99
Sodium 01          140                 139  02/03/2024         mmol/L   134-144
Widget Antibody    <1                                                 <1.0
"""


def labcorp_extraction() -> dict:
    ex = copy.deepcopy(LAB_EXTRACTION)
    ex["panels"][0]["results"][0]["flag"] = "High"
    return ex


class ColumnAwareGateTest(unittest.TestCase):
    """The value, flag, units and range must sit in their own columns of the row."""

    def verify(self, ex, ocr=LAB_OCR):
        return intake.verify_lab(ex, ocr, NAME, DOB, today=TODAY)

    def one(self, ocr_row: str, **result) -> list[str]:
        base = {"test_name": "Glucose", "value": "130", "units": "mg/dL",
                "ref_range": "70-99", "flag": "H", "category": "chemistry"}
        ex = copy.deepcopy(LAB_EXTRACTION)
        ex["panels"][0]["results"][0] = dict(base, **result)
        ocr = LAB_OCR.replace("Glucose            105     H     mg/dL    70-99", ocr_row)
        return self.verify(ex, ocr)

    def test_labcorp_layout_passes(self):
        self.assertEqual(self.verify(labcorp_extraction(), LABCORP_OCR), [])

    def test_labcorp_previous_result_is_never_the_value(self):
        ex = labcorp_extraction()
        ex["panels"][0]["results"][0]["value"] = "98"
        self.assertTrue(self.verify(ex, LABCORP_OCR))

    def test_plain_row_passes(self):
        self.assertEqual(self.one("Glucose  130  H  mg/dL  70-99"), [])

    def test_must_reject(self):
        cases = [
            ("range low end as value", "Glucose 130 H mg/dL 65-99",
             dict(value="65", ref_range="65-99")),
            ("range high end as value", "Glucose 130 H 65 - 99 mg/dL",
             dict(value="99", ref_range="65 - 99")),
            ("footnote code as value", "Glucose 01 130 High mg/dL 70-99",
             dict(value="01", flag="High")),
            ("flag not printed", "Glucose 130 mg/dL 70-99", dict(flag="L")),
            ("units letter read as a flag", "Glucose 130 H mg/dL 70-99",
             dict(units="L")),
            ("wrong flag", "Glucose 130 H mg/dL 70-99", dict(flag="L")),
            ("dangling sign", "Glucose - 130 mg/dL 70-99", dict(flag=None)),
        ]
        for label, row, result in cases:
            with self.subTest(label):
                fails = self.one(row, **result)
                self.assertTrue(any("Glucose" in f for f in fails), fails)

    def test_flag_extracted_but_units_follow_the_value(self):
        ex = copy.deepcopy(LAB_EXTRACTION)
        ex["panels"][0]["results"][1]["flag"] = "L"      # "Sodium 140 mmol/L"
        self.assertTrue(any("Sodium" in f for f in self.verify(ex)))

    def test_dangling_minus_before_value(self):
        ex = extraction_with({"test_name": "Base Excess", "value": "2.1", "units": None,
                              "ref_range": None, "flag": None, "category": "chemistry"})
        fails = self.verify(ex, lab_with_row("Base Excess - 2.1"))
        self.assertTrue(any("Base Excess" in f for f in fails))

    def test_substring_test_name_never_matches_a_longer_row(self):
        ex = extraction_with({"test_name": "HDL CHOLESTEROL", "value": "160", "units": None,
                              "ref_range": None, "flag": "H", "category": "chemistry"})
        fails = self.verify(ex, lab_with_row("NON HDL CHOLESTEROL 160 H"))
        self.assertTrue(any("HDL CHOLESTEROL" in f for f in fails))
        both = lab_with_row("HDL CHOLESTEROL 45\nNON HDL CHOLESTEROL 160 H")
        self.assertTrue(any("HDL CHOLESTEROL" in f for f in self.verify(ex, both)))

    def test_column_wise_ocr_rejects(self):
        ex = extraction_with({"test_name": "Creatinine", "value": "95", "units": None,
                              "ref_range": None, "flag": None, "category": "chemistry"})
        ocr = lab_with_row("Glucose\nBUN\nCreatinine\n95\n14\n1.0")
        self.assertTrue(any("Creatinine" in f for f in self.verify(ex, ocr)))

    def test_units_string_as_test_name_rejects(self):
        ex = extraction_with({"test_name": "mg/dL", "value": "105", "units": "mg/dL",
                              "ref_range": "70-99", "flag": "H", "category": "chemistry"})
        self.assertTrue(any("mg/dL" in f for f in self.verify(ex)))

    def test_name_problem(self):
        units = {"mg/dl", "mmol/l"}
        self.assertIsNone(intake.name_problem("Glucose", units))
        self.assertIsNone(intake.name_problem("BUN/Creatinine Ratio", units))
        self.assertIsNotNone(intake.name_problem("mg/dL", units))
        self.assertIsNotNone(intake.name_problem("123", units))
        self.assertIsNotNone(intake.name_problem("mmol/l", units))

    def test_dropped_result_row_rejects(self):
        ex = copy.deepcopy(LAB_EXTRACTION)
        del ex["panels"][0]["results"][1]                    # Sodium not extracted
        fails = self.verify(ex)
        self.assertTrue(any("not extracted" in f for f in fails), fails)

    def test_interpretation_and_footer_lines_are_not_result_rows(self):
        ocr = LAB_OCR + (
            "Interpretation notes:\n"
            "Optimal: 70 - 99\n"
            "Elevated: >125\n"
            "Age band 18-39 40-59 >60\n"
            "Lab Director - Sample Person MD 2.01 report questions call client services 800-555\n"
        )
        self.assertEqual(self.verify(LAB_EXTRACTION, ocr), [])
        ex = copy.deepcopy(LAB_EXTRACTION)
        del ex["panels"][0]["results"][1]                    # Sodium not extracted
        fails = self.verify(ex, ocr)
        self.assertEqual(sum("not extracted" in f for f in fails), 1, fails)

    def test_row_without_header_rejects(self):
        ocr = LAB_OCR.replace("Test               Result  Flag  Units    Reference Interval\n", "")
        self.assertTrue(self.verify(LAB_EXTRACTION, ocr))


class CompletenessAndFieldTest(unittest.TestCase):
    """Every result-shaped row under the header must be extracted, and the
    extracted range and units must each be one well-formed field."""

    ROWS = {
        "range then units": ("Fasting Glucose 130 H 65-99 mg/dL", None),
        "units only": ("eGFR 45 L mL/min/1.73",
                       dict(test_name="eGFR", value="45", flag="L",
                            units="mL/min/1.73", ref_range=None)),
        "flag only": ("BUN/Creatinine Ratio 31 H",
                      dict(test_name="BUN/Creatinine Ratio", value="31", flag="H",
                           units=None, ref_range=None)),
        "qualitative reactive": ("HIV Ab Reactive",
                                 dict(test_name="HIV Ab", value="Reactive", flag=None,
                                      units=None, ref_range=None)),
        "qualitative positive": ("Hep B Surface Ag Positive",
                                 dict(test_name="Hep B Surface Ag", value="Positive",
                                      flag=None, units=None, ref_range=None)),
        "trailing site code": ("Potassium 4.1 mmol/L 3.5-5.2 EN",
                               dict(test_name="Potassium", value="4.1", flag=None,
                                    units="mmol/L", ref_range="3.5-5.2")),
        "digit-led name": ("25-OH Vitamin D 12 L",
                           dict(test_name="25-OH Vitamin D", value="12", flag="L",
                                units=None, ref_range=None)),
        "urinalysis colour": ("Color Yellow Yellow",
                              dict(test_name="Color", value="Yellow", flag=None,
                                   units=None, ref_range="Yellow")),
        "urinalysis clarity": ("Appearance Cloudy Clear",
                               dict(test_name="Appearance", value="Cloudy", flag=None,
                                    units=None, ref_range="Clear")),
        "not estab. range": ("Vitamin K1 0.40 ng/mL Not Estab.",
                             dict(test_name="Vitamin K1", value="0.40", flag=None,
                                  units="ng/mL", ref_range="Not Estab.")),
        "ratio units with a qualifier": ("Albumin/Creatinine Ratio 12 mg/g creat 0-29",
                                         dict(test_name="Albumin/Creatinine Ratio", value="12",
                                              flag=None, units="mg/g creat",
                                              ref_range="0-29")),
        "footnote before a word value": ("Color, Urine 01 Yellow Yellow",
                                         dict(test_name="Color, Urine", value="Yellow",
                                              flag=None, units=None, ref_range="Yellow")),
        "word/word range": ("Protein, Urine 01 Trace Negative/Trace",
                            dict(test_name="Protein, Urine", value="Trace", flag=None,
                                 units=None, ref_range="Negative/Trace")),
        "flag glued to value": ("Potassium 6.1* mmol/L 3.5-5.2",
                                dict(test_name="Potassium", value="6.1", flag="*",
                                     units="mmol/L", ref_range="3.5-5.2")),
    }

    def verify(self, ex, ocr):
        return intake.verify_lab(ex, ocr, NAME, DOB, today=TODAY)

    def test_unextracted_row_of_every_shape_rejects(self):
        for label, (row, _) in self.ROWS.items():
            with self.subTest(label):
                fails = self.verify(LAB_EXTRACTION, lab_with_row(row))
                self.assertTrue(any("was not extracted" in f for f in fails), fails)

    def test_extracted_row_of_every_shape_passes(self):
        for label, (row, result) in self.ROWS.items():
            if result is None:          # range-then-units contradicts this header
                continue
            with self.subTest(label):
                ex = extraction_with(dict(result, category="chemistry"))
                self.assertEqual(self.verify(ex, lab_with_row(row)), [])

    def test_glued_flag_and_not_estab_accept_each_faithful_model_answer(self):
        glued = "Potassium 6.1* mmol/L 3.5-5.2"
        base = dict(test_name="Potassium", units="mmol/L", ref_range="3.5-5.2",
                    category="chemistry")
        for value, flag in (("6.1", "*"), ("6.1*", None), ("6.1*", "*")):
            with self.subTest(value=value, flag=flag):
                ex = extraction_with(dict(base, value=value, flag=flag))
                self.assertEqual(self.verify(ex, lab_with_row(glued)), [])
        nest = "Vitamin K1 0.40 ng/mL Not Estab."
        kbase = dict(test_name="Vitamin K1", value="0.40", flag=None, units="ng/mL",
                     category="chemistry")
        for rr in ("Not Estab.", None):
            with self.subTest(ref_range=rr):
                ex = extraction_with(dict(kbase, ref_range=rr))
                self.assertEqual(self.verify(ex, lab_with_row(nest)), [])

    def test_glued_flag_and_not_estab_tolerance_stays_strict(self):
        glued = "Potassium 6.1* mmol/L 3.5-5.2"
        base = dict(test_name="Potassium", units="mmol/L", ref_range="3.5-5.2",
                    category="chemistry")
        for row, value, flag in ((glued, "6.2*", None), (glued, "6.2", "*"),
                                 (glued, "6.1*", "H"), (glued, "6.1", None),
                                 ("Potassium 6.1 mmol/L 3.5-5.2", "6.1*", None)):
            with self.subTest(row=row, value=value, flag=flag):
                ex = extraction_with(dict(base, value=value, flag=flag))
                self.assertNotEqual(self.verify(ex, lab_with_row(row)), [])
        kbase = dict(test_name="Vitamin K1", flag=None, units="ng/mL", category="chemistry")
        for row, value, rr in (("Vitamin K1 0.40 ng/mL Not Estab.", "0.41", None),
                               ("Vitamin K1 0.40 ng/mL Not Estab.", "0.40", "Not established"),
                               ("Vitamin K1 0.40 Not Estab. ng/mL", "0.40", None)):
            with self.subTest(row=row, value=value, ref_range=rr):
                ex = extraction_with(dict(kbase, value=value, ref_range=rr))
                fails = self.verify(ex, lab_with_row(row))
                self.assertNotEqual(fails, [])

    def test_two_token_units_only_as_ratio_plus_qualifier(self):
        self.assertIsNone(intake.field_problem({"units": "mg/g creat"}))
        for units in ("mg/dL 70-99", "mg/dL high", "mg/dL H", "mg/dL negative", "mg dL",
                      "mg/g creat extra", "mg/g Creat", "mg/g 12"):
            with self.subTest(units=units):
                self.assertEqual(intake.field_problem({"units": units}),
                                 "units are not a single unit token")

    def test_urinalysis_word_rows_stay_strict(self):
        cases = (
            # footnote code before a word value
            ("Color, Urine 01 Yellow Yellow", dict(value="Amber", ref_range="Yellow")),
            ("Color, Urine 01 Yellow Yellow", dict(value="Yellow", ref_range="Amber")),
            ("Color, Urine 01 Yellow Yellow", dict(value="01", ref_range=None)),
            ("Color, Urine 01 Yellow Yellow", dict(value="Yellow", flag="01", ref_range="Yellow")),
            ("Color, Urine 01 Yellow Yellow", dict(value="Yellow", ref_range=None)),
            # word/word range
            ("Protein, Urine 01 Trace Negative/Trace", dict(value="Trace", ref_range="Negative/Small")),
            ("Protein, Urine 01 Trace Negative/Trace", dict(value="Trace", ref_range="Negative")),
            ("Protein, Urine 01 Trace Negative/Trace", dict(value="Small", ref_range="Negative/Trace")),
            # wrapped word value
            ("Color, Urine 01\nYellow Yellow", dict(value="Amber", ref_range="Yellow")),
            ("Color, Urine 01\nYellow Yellow", dict(value="Yellow", ref_range="Clear")),
        )
        for row, fields in cases:
            with self.subTest(row=row, **fields):
                r = dict(dict(test_name="Color, Urine" if row.startswith("Color") else "Protein, Urine",
                              flag=None, units=None, category="urinalysis"), **fields)
                self.assertNotEqual(self.verify(extraction_with(r), lab_with_row(row)), [])

    def test_wrapped_word_value_passes_and_is_required(self):
        row = "Color, Urine 01\nYellow Yellow"
        ex = extraction_with(dict(test_name="Color, Urine", value="Yellow", flag=None, units=None,
                                  ref_range="Yellow", category="urinalysis"))
        self.assertEqual(self.verify(ex, lab_with_row(row)), [])
        fails = self.verify(LAB_EXTRACTION, lab_with_row(row))
        self.assertTrue(any("was not extracted" in f for f in fails), fails)

    def test_word_range_grammar(self):
        for rr in ("Negative/Trace", "Negative / Trace", "Clear/Hazy", "Trace", "Negative"):
            with self.subTest(rr=rr):
                self.assertIsNone(intake.field_problem({"ref_range": rr}))
        for rr in ("Negative/Trace mg/dL", "Negative/", "Negative/5", "Negative or Trace",
                   "Normal/Abnormalish"):
            with self.subTest(rr=rr):
                self.assertEqual(intake.field_problem({"ref_range": rr}),
                                 "reference range is not a single printed range")

    def test_schema_moves_a_glued_flag_off_the_value(self):
        raw = copy.deepcopy(LAB_EXTRACTION)
        raw["panels"][0]["results"].append(dict(test_name="Potassium", value="6.1*", flag=None,
                                                units="mmol/L", ref_range="3.5-5.2"))
        r = intake.validate_lab_schema(raw)["panels"][0]["results"][-1]
        self.assertEqual((r["value"], r["flag"]), ("6.1", "*"))

    def test_a_row_named_only_result_with_a_number_is_still_a_row(self):
        fails = self.verify(LAB_EXTRACTION, lab_with_row("Result 5 mg/dL 0-10"))
        self.assertTrue(any("was not extracted" in f for f in fails), fails)
        ex = extraction_with(dict(test_name="Result", value="5", flag=None, units="mg/dL",
                                  ref_range="0-10", category="chemistry"))
        self.assertEqual(self.verify(ex, lab_with_row("Result 5 mg/dL 0-10")), [])

    def test_interpretation_header_and_footer_lines_are_not_rows(self):
        for line in ("Desirable <200 mg/dL", "Very High 240 mg/dL", "Borderline High 200-239",
                     "Result Negative", "Questions? Call 800-555-0100",
                     "Lab Director Phone 800 555-0100", "Client Services (800) 555-0100",
                     "Ref. Interval 100-199 0-149 >39 0-99 0-99"):
            with self.subTest(line=line):
                self.assertEqual(self.verify(LAB_EXTRACTION, lab_with_row(line)), [])

    def test_spaced_age_table_under_a_heading_is_not_a_wrapped_row(self):
        table = "Age Male (mg/dL) Female (mg/dL)\n20 - 29 Years 10 - 20 12 - 22"
        self.assertEqual(self.verify(LAB_EXTRACTION, lab_with_row(table)), [])
        # A real wrapped row still counts: value first, then a spaced range.
        fails = self.verify(LAB_EXTRACTION, lab_with_row("Glucose, Plasma\n95 mg/dL 65 - 99"))
        self.assertTrue(any("was not extracted" in f for f in fails), fails)

    def test_range_then_units_under_units_first_header_rejects(self):
        ex = extraction_with({"test_name": "Fasting Glucose", "value": "130", "flag": "H",
                              "units": "mg/dL", "ref_range": "65-99", "category": "chemistry"})
        fails = self.verify(ex, lab_with_row("Fasting Glucose 130 H 65-99 mg/dL"))
        self.assertTrue(any("Fasting Glucose" in f for f in fails), fails)

    def test_quest_style_header_is_not_a_results_header(self):
        # Kept fail-closed by decision: no document in the corpus uses this
        # layout, so it goes to manual import rather than an untested parser.
        quest = LAB_OCR.replace(
            "Test               Result  Flag  Units    Reference Interval",
            "Test Name    In Range   Out Of Range   Reference Range   Lab")
        fails = self.verify(LAB_EXTRACTION, quest)
        self.assertTrue(any("no results-table header" in f for f in fails), fails)

    def test_field_shapes(self):
        ok = [dict(ref_range=r) for r in ("70-99", "65 - 99", "<1.0", ">=60",
                                           "> OR = 60", "Negative", "Non Reactive")]
        ok += [dict(units=u) for u in ("mg/dL", "mL/min/1.73", "x10E3/uL", "%")]
        bad = [dict(ref_range=r) for r in ("mg/dL 70-99", "70-99 H", "see note", "99")]
        bad += [dict(units=u) for u in ("mg/dL 70-99", "70-99", "5", "mg dL")]
        for r in ok:
            with self.subTest(ok=r):
                self.assertIsNone(intake.field_problem(r))
        for r in bad:
            with self.subTest(bad=r):
                self.assertIsNotNone(intake.field_problem(r))

    def test_folded_fields_reject_even_when_row_matches(self):
        ex = copy.deepcopy(LAB_EXTRACTION)
        ex["panels"][0]["results"][1]["units"] = "mmol/L 134-144"
        ex["panels"][0]["results"][1]["ref_range"] = None
        fails = self.verify(ex, LAB_OCR)
        self.assertTrue(any("Sodium: units" in f for f in fails), fails)

    def test_two_up_line_goes_manual(self):
        row = "WBC 5.2 x10E3/uL 3.4-10.8 RBC 4.50 x10E6/uL 4.14-5.80"
        for res in ([{"test_name": "WBC", "value": "5.2", "units": "x10E3/uL",
                      "ref_range": "3.4-10.8"}],
                    [{"test_name": "WBC", "value": "5.2", "units": "x10E3/uL",
                      "ref_range": "3.4-10.8"},
                     {"test_name": "RBC", "value": "4.50", "units": "x10E6/uL",
                      "ref_range": "4.14-5.80"}]):
            ex = copy.deepcopy(LAB_EXTRACTION)
            for r in res:
                ex["panels"][0]["results"].append(dict(r, flag=None, category="hematology"))
            fails = self.verify(ex, lab_with_row(row))
            self.assertTrue(any("two results" in f for f in fails), fails)

    def test_previous_column_needs_its_date(self):
        prev = intake.TableHeader(units_first=True, previous=True)
        # A row with a previous result prints the previous value and its date.
        self.assertTrue(intake._is_result_row("Ratio Index 3.1 3.4 01/02/2020 ratio 0.0-5.0", prev))
        # An interpretation table under a result (risk multiples by sex) is not a row,
        # and bare extra numbers never count without a previous-result header.
        self.assertFalse(intake._is_result_row("2X Avg.Risk 9.6 7.1", prev))
        self.assertFalse(intake._is_result_row("Avg.Risk 5.0 4.4", prev))
        self.assertFalse(intake._is_result_row("Ratio Index 3.1 3.4 01/02/2020 ratio 0.0-5.0"))

    def test_flag_followed_by_spaced_range_is_not_two_up(self):
        lines = intake.ocr_lines(lab_with_row("Potassium 6.9 HH mmol/L 3.5 - 5.2"))
        headers = {i: h for i, ln in enumerate(lines)
                   if (h := intake.parse_header(ln)) is not None}
        self.assertEqual(intake.two_up_lines(lines, headers), [])


class FailOpenPathTest(unittest.TestCase):
    """Rows that must never verify: values attributed across a column-wise
    dump, values that are not results, dropped rows the completeness check
    must see, and the tolerances that must stay narrow."""

    def verify(self, ocr_rows: str, *results: dict) -> list[str]:
        ex = copy.deepcopy(LAB_EXTRACTION)
        ex["panels"][0]["results"].extend(results)
        return intake.verify_lab(ex, lab_with_row(ocr_rows), NAME, DOB, today=TODAY)

    @staticmethod
    def r(name, value, units=None, rr=None, flag=None, category="chemistry"):
        return dict(test_name=name, value=value, units=units, ref_range=rr, flag=flag,
                    category=category)

    def test_column_wise_word_dump_never_attributes_a_value(self):
        dump = "Color, Urine 01\nAppearance, Urine 01\nYellow Yellow\nClear Clear"
        for res in ((self.r("Appearance, Urine", "Yellow", rr="Yellow", category="urinalysis"),),
                    (self.r("Color, Urine", "Yellow", rr="Yellow", category="urinalysis"),
                     self.r("Appearance, Urine", "Clear", rr="Clear", category="urinalysis"))):
            with self.subTest(n=len(res)):
                self.assertTrue(self.verify(dump, *res))

    def test_column_wise_numeric_dump_never_attributes_a_value(self):
        dump = "Glucose 01\nSodium 01\n95 mg/dL 65-99\n140 mmol/L 134-144"
        self.assertTrue(self.verify(dump, self.r("Sodium", "95", "mg/dL", "65-99")))
        fails = self.verify(dump, self.r("Glucose", "95", "mg/dL", "65-99"),
                            self.r("Sodium", "140", "mmol/L", "134-144"))
        self.assertTrue(any("was not extracted" in f or "column-wise" in f for f in fails), fails)

    def test_a_nameless_value_line_must_be_a_wrapped_rows_second_line(self):
        fails = self.verify("95 mg/dL 65-99")
        self.assertTrue(any("was not extracted" in f for f in fails), fails)
        self.assertEqual(self.verify("Glucose, Plasma 01\n95 mg/dL 65-99",
                                     self.r("Glucose, Plasma", "95", "mg/dL", "65-99")), [])

    def test_column_wise_dump_with_digit_names_never_attributes_a_value(self):
        for values in ("512 pg/mL 232-1245\n12.4 ng/mL >3.0", "512\n12.4 ng/mL >3.0",
                       "512 pg/mL 232-1245\n12.4 H ng/mL >3.0", "512 pg/mL 232-1245\n12.4"):
            with self.subTest(values=values):
                dump = "Vitamin B12 01\nFolate 01\n" + values
                self.assertTrue(self.verify(dump, self.r("Folate", "512", "pg/mL", "232-1245")))
                self.assertTrue(self.verify(dump, self.r("Folate", "512")))
        self.assertEqual(self.verify("Folate 01\n12.4 ng/mL >3.0",
                                     self.r("Folate", "12.4", "ng/mL", ">3.0")), [])

    def test_value_lines_under_a_name_list_must_be_covered(self):
        # The completeness side on its own, apart from the column-wise check.
        def required(body):
            lines = intake.ocr_lines(LAB_OCR.splitlines()[4] + "\n" + body)
            headers = {k: h for k, ln in enumerate(lines)
                       if (h := intake.parse_header(ln)) is not None}
            return sorted(intake.result_row_lines(lines, headers))
        self.assertEqual(required("Vitamin B12 01\nFolate 01\n512\n12.4 ng/mL >3.0"), [3, 4])
        self.assertEqual(required("Vitamin B12 01\nFolate 01\n512 pg/mL 232-1245\n"
                                  "12.4 H ng/mL >3.0"), [3, 4])
        self.assertEqual(required("Folate 01\n12.4 ng/mL >3.0"), [1, 2])
        self.assertEqual(required("Glucose 95 mg/dL 65-99\n140"), [1])   # not under a bare name
        self.assertEqual(required("95\n140"), [])                        # header, not a name, above
        self.assertTrue(intake._bare_name_line("Vitamin B12 01"))
        self.assertFalse(intake._bare_name_line("Glucose 95 mg/dL 65-99"))

    def test_column_dump_names_with_symbols_never_attribute_a_value(self):
        for dump, name, value, units, rr in (
                ("Neutrophils % 01\nLymphs % 01\n62 % 40-74\n30 % >14", "Lymphs %",
                 "62", "%", "40-74"),
                ("Neut % 01\nLymph % 01\n62 % 40-74\n30 % >14\n8", "Lymph %",
                 "62", "%", "40-74"),
                ("Iron & TIBC 01\nUIBC & Iron 01\n80 ug/dL 38-169\n12.4 ng/mL >3.0",
                 "UIBC & Iron", "80", "ug/dL", "38-169"),
                ("Lymphs [%] 01\nMonos [%] 01\n30 % 14-46\n8 % <12", "Monos [%]",
                 "30", "%", "14-46"),
                ("Neutrophils # 01\nLymphs # 01\n4.1 x10E3/uL 1.4-7.0\n2", "Lymphs #",
                 "4.1", "x10E3/uL", "1.4-7.0")):
            with self.subTest(dump=dump):
                self.assertTrue(self.verify(dump, self.r(name, value, units, rr)))
        self.assertEqual(self.verify("Lymphs % 01\n30 % 14-46",
                                     self.r("Lymphs %", "30", "%", "14-46")), [])
        for line in ("Neutrophils % 01", "Lymphs #", "Iron & TIBC 01", "Monos [%]", "Na+ 01",
                     "BUN/Creatinine Ratio 01", "T4/T3 Ratio 01", "Vitamin B12"):
            with self.subTest(line=line):
                self.assertTrue(intake._bare_name_line(line))
        for line in ("Lymphs % 30", "Lymphs [%] 14-46", "Lymphs % 03/04/2025",
                     "Lymphs % x10E3/uL", "Lymphs %: see note", "% Lymphs", "62 % 40-74", ""):
            with self.subTest(line=line):
                self.assertFalse(intake._bare_name_line(line))

    def test_column_wise_check_on_its_own(self):
        # Without the value lines' completeness rule: the name lists alone.
        for names in (["Color, Urine 01", "Appearance, Urine 01"], ["Vitamin B12 01", "Folate 01"],
                      ["Vitamin B12", "Folate"], ["Glucose 01", "Sodium 01"]):
            with self.subTest(names=names):
                self.assertTrue(intake._column_wise(names + ["95 mg/dL 65-99"], 1, {}))
        self.assertFalse(intake._column_wise(
            ["Glucose 01", "95 mg/dL 65-99", "Sodium 01", "140 mmol/L 134-144"], 2, {}))
        self.assertFalse(intake._column_wise(
            ["Comment: see note", "Sodium 01", "140 mmol/L 134-144"], 1, {}))

    def test_a_qualitative_value_is_never_split_into_value_and_units(self):
        for row, value, units, rr in (("HCV RNA Not Detected", "Not", "Detected", None),
                                      ("HIV Ab Non Reactive Non Reactive", "Non", "Reactive",
                                       "Non Reactive"),
                                      ("HCV RNA Not Detected Not Detected", "Not", None,
                                       "Not Detected Detected")):
            with self.subTest(row=row):
                name = row.rsplit(" ", 2 if rr is None else 4)[0]
                self.assertTrue(self.verify(row, self.r(name, value, units, rr)))
        for v in ("Not", "Non", "Negative Not"):
            with self.subTest(value=v):
                self.assertEqual(intake.value_problem(v), "qualitative value is cut short")
        for u in ("Detected", "Reactive", "Negative"):
            with self.subTest(units=u):
                self.assertEqual(intake.field_problem({"units": u}),
                                 "units are not a single unit token")
        self.assertEqual(self.verify("HCV RNA Not Detected",
                                     self.r("HCV RNA", "Not Detected")), [])

    def test_a_value_that_is_not_a_result_never_verifies(self):
        for value in ("Pending", "TNP", "QNS", "See Note", "Cancelled"):
            with self.subTest(value=value):
                fails = self.verify("Hemoglobin A1c %s" % value, self.r("Hemoglobin A1c", value))
                self.assertIn("Hemoglobin A1c: value is not a number or a qualitative result word",
                              fails)
        for value in ("95", "<0.5", "1,250", "-2.1", "Negative", "Non Reactive", "Trace"):
            with self.subTest(value=value):
                self.assertIsNone(intake.value_problem(value))

    def test_a_dropped_ca_19_9_row_is_caught(self):
        for row, name, value, units, rr in (("CA 19-9 23 U/mL 0-35", "CA 19-9", "23", "U/mL", "0-35"),
                                            ("CA 15-3 12 U/mL 0-25", "CA 15-3", "12", "U/mL", "0-25")):
            with self.subTest(row=row):
                fails = self.verify(row)
                self.assertTrue(any("was not extracted" in f for f in fails), fails)
                self.assertEqual(self.verify(row, self.r(name, value, units, rr)), [])
        for line in ("Reference Interval 0-35", "Ref Range 3.5-5.0 mmol/L",
                     "Interval 100-199 0-149 >39", "Ref 70 mg/dL 65-99"):
            with self.subTest(line=line):
                self.assertEqual(self.verify(line), [])

    def test_a_dropped_row_with_an_amount_word_in_its_name_is_caught(self):
        row = "Absolute Large Unstained Cells 0.1 x10E3/uL"
        fails = self.verify(row)
        self.assertTrue(any("was not extracted" in f for f in fails), fails)
        self.assertEqual(self.verify(row, self.r("Absolute Large Unstained Cells", "0.1",
                                                 "x10E3/uL")), [])

    def test_a_not_estab_row_never_takes_a_fabricated_range(self):  # kills M2
        fails = self.verify("Vitamin K1 0.40 ng/mL Not Estab.",
                            self.r("Vitamin K1", "0.40", "ng/mL", "0-5"))
        self.assertTrue(any("Vitamin K1" in f for f in fails), fails)

    def test_only_not_estab_stands_in_for_a_null_range(self):  # kills M23
        fails = self.verify("Hepatitis Index 0.3 IU/mL Not Detected",
                            self.r("Hepatitis Index", "0.3", "IU/mL"))
        self.assertTrue(any("Hepatitis Index" in f for f in fails), fails)

    def test_a_footnote_code_is_skipped_only_before_a_value(self):  # kills M14
        fails = self.verify("Base Excess 01 -2.1 mmol/L", self.r("Base Excess", "-2.1", "mmol/L"))
        self.assertTrue(any("Base Excess" in f for f in fails), fails)

    def test_a_units_qualifier_needs_a_ratio_unit(self):  # kills M17
        for u in ("mg creat", "units total", "mg/dL negative", "mg/dL high", "mg/dL result",
                  "mg/dL detected", "mg/dL elevated"):
            with self.subTest(units=u):
                self.assertEqual(intake.field_problem({"units": u}),
                                 "units are not a single unit token")
        self.assertIsNone(intake.field_problem({"units": "mg/g creat"}))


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
        fails = intake.patient_gate(other, NAME, DOB)
        self.assertIn("patient name not found next to a patient label", fails)
        self.assertIn("a patient label names another person", fails)

    def test_wrong_dob_fails(self):
        self.assertIn("patient DOB not found next to a patient label",
                      intake.patient_gate(LAB_OCR, NAME, "1980-02-01"))

    def test_dob_is_a_whole_token(self):
        # 1/2/80 must not match inside 11/2/80 (or 1/2/801).
        for printed in ("11/2/80", "1/2/801", "01/02/19801"):
            with self.subTest(printed=printed):
                ocr = LAB_OCR.replace("01/02/1980", printed)
                self.assertIn("patient DOB not found next to a patient label",
                              intake.patient_gate(ocr, NAME, DOB))
        self.assertEqual(intake.patient_gate(LAB_OCR.replace("01/02/1980", "1/2/80"),
                                             NAME, DOB), [])

    def test_name_and_dob_must_sit_next_to_a_label(self):
        far = ("ACME Reference Laboratory\nPatient: see page 2\nfiller one\nfiller two\nfiller three\n"
               "Comment: Alex Example, 01/02/1980\n")
        fails = intake.patient_gate(far, NAME, DOB)
        self.assertIn("patient name not found next to a patient label", fails)
        self.assertIn("patient DOB not found next to a patient label", fails)

    def test_guarantor_or_subscriber_is_not_the_patient(self):
        for role in ("Guarantor", "Subscriber", "Insured"):
            with self.subTest(role=role):
                ocr = ("ACME Reference Laboratory\n"
                       "Patient: SAMPLE, JORDAN    DOB: 05/06/1990\n"
                       "%s: EXAMPLE, ALEX    DOB: 01/02/1980\n" % role)
                self.assertIn("a patient label names another person",
                              intake.patient_gate(ocr, NAME, DOB))

    def test_patient_only_in_a_role_line_is_rejected(self):
        # The configured patient appears only as guarantor / responsible party;
        # the patient label names somebody else.
        cases = (
            "Patient: EXAMPLE, SAM  DOB: 05/06/1982\nGuarantor: EXAMPLE, ALEX  DOB: 01/02/1980",
            "Patient: SAMPLE, ALEX  DOB: 05/06/1990\nGuarantor: EXAMPLE, ALEX  DOB: 01/02/1980",
            "Patient Name SAMPLE, JORDAN  DOB 05/06/1990\nGuarantor Name EXAMPLE, ALEX  DOB 01/02/1980",
            "Patient Name   DOB\nSAMPLE, JORDAN   05/06/1990\nResponsible Party: EXAMPLE, ALEX 01/02/1980",
            "Patient: SAMPLE, JORDAN\nPolicy Holder: EXAMPLE, ALEX  DOB: 01/02/1980",
            "Patient: SAMPLE, JORDAN  Parent/Guardian: EXAMPLE, ALEX  DOB: 01/02/1980",
            "Patient: SAMPLE, JORDAN\nOrdering Physician: EXAMPLE, ALEX  DOB: 01/02/1980",
        )
        for ocr in cases:
            with self.subTest(ocr=ocr):
                fails = intake.patient_gate("ACME Reference Laboratory\n" + ocr + "\n", NAME, DOB)
                self.assertTrue(fails)
                self.assertIn("patient name not found next to a patient label", fails)

    def test_pt_label_dob_reach_and_more_roles_reject(self):
        cases = (
            "Pt Name: SAMPLE, JORDAN  DOB/Age: 05/06/1990 (36)\n"
            "Account Holder: EXAMPLE, ALEX  DOB: 01/02/1980",
            "Pet: Rex\nOwner Name: EXAMPLE, ALEX DOB: 01/02/1980",
            "Patient: SAMPLE, JORDAN  DOB: 05/06/1990\nMember: EXAMPLE, ALEX  DOB: 01/02/1980",
            "Patient: SAMPLE, JORDAN  DOB: 05/06/1990\nClient: EXAMPLE, ALEX  DOB: 01/02/1980",
            "Patient: SAMPLE, JORDAN  DOB: 05/06/1990\nBill To: EXAMPLE, ALEX  DOB: 01/02/1980",
            "Patient: SAMPLE, JORDAN  DOB: 05/06/1990\nMother: EXAMPLE, ALEX  DOB: 01/02/1980",
            "Patient: SAMPLE, JORDAN  DOB: 05/06/1990\nFather: EXAMPLE, ALEX  DOB: 01/02/1980",
        )
        for ocr in cases:
            with self.subTest(ocr=ocr):
                fails = intake.patient_gate("ACME Reference Laboratory\n" + ocr + "\n", NAME, DOB)
                self.assertIn("patient name not found next to a patient label", fails)

    def test_prothrombin_time_lines_are_not_patient_labels(self):
        for line in ("PT: 11.2 sec 9.1-12.0", "PT:INR ratio 1.0", "PT: INR 1.0", "pt:inr 1.0",
                     "PT 11.2 sec 9.1-12.0", "Pt: 11.2 sec"):
            with self.subTest(line=line):
                self.assertEqual(intake.patient_gate(LAB_OCR + line + "\n", NAME, DOB), [])

    def test_another_patient_under_an_all_caps_pt_label_rejects(self):
        cases = (
            "PT NAME: SAMPLE, JORDAN    Ref Name: EXAMPLE, ALEX  DOB: 01/02/1980",
            "PT. NAME: SAMPLE, JORDAN    Ref Name: EXAMPLE, ALEX  DOB: 01/02/1980",
            "pt name: SAMPLE, JORDAN    Ref Name: EXAMPLE, ALEX  DOB: 01/02/1980",
            "PT: SAMPLE, JORDAN   Contact Name: EXAMPLE, ALEX  DOB: 01/02/1980",
            "PT: JORDAN SAMPLE   Contact Name: EXAMPLE, ALEX  DOB: 01/02/1980",
            "Pt: Jordan Sample\nName EXAMPLE, ALEX DOB 01/02/1980",
            "PT NAME: SAMPLE, JORDAN   AGE: 10\nAccount Holder EXAMPLE, ALEX   DOB: 01/02/1980",
            "PT NAME: SAMPLE, JORDAN\nName EXAMPLE, ALEX DOB 01/02/1980",
        )
        for ident in cases:
            with self.subTest(ident=ident):
                ocr = LAB_OCR.replace("Patient: EXAMPLE, ALEX    DOB: 01/02/1980", ident)
                self.assertTrue(intake.patient_gate(ocr, NAME, DOB))

    def test_broad_roles_count_without_a_colon(self):
        for ident in ("Patient: SAMPLE, JORDAN\nMember Name EXAMPLE, ALEX   DOB: 01/02/1980",
                      "PATIENT NAME: SAMPLE, JORDAN\nBill To EXAMPLE, ALEX DOB 01/02/1980",
                      "Pt Name SAMPLE, JORDAN\nMother EXAMPLE, ALEX DOB 01/02/1980",
                      "Patient SAMPLE, REX\nOwner EXAMPLE, ALEX DOB 01/02/1980"):
            with self.subTest(ident=ident):
                ocr = LAB_OCR.replace("Patient: EXAMPLE, ALEX    DOB: 01/02/1980", ident)
                self.assertTrue(intake.patient_gate(ocr, NAME, DOB))

    def test_ids_and_account_fields_on_the_patient_line_are_not_roles(self):
        for line in ("Patient: EXAMPLE, ALEX  Member ID: 123  DOB: 01/02/1980",
                     "Patient: EXAMPLE, ALEX  Client #: 55  DOB: 01/02/1980",
                     "Patient: EXAMPLE, ALEX  Client ID 55  DOB: 01/02/1980",
                     "Patient: EXAMPLE, ALEX  Acct: 9  DOB: 01/02/1980",
                     "Patient: EXAMPLE, ALEX  Member Number 77  DOB: 01/02/1980"):
            with self.subTest(line=line):
                ocr = LAB_OCR.replace("Patient: EXAMPLE, ALEX    DOB: 01/02/1980", line)
                self.assertEqual(intake.patient_gate(ocr, NAME, DOB), [])

    def test_pt_name_label_must_name_the_patient(self):
        ocr = "Pt Name: SAMPLE, JORDAN  DOB: 01/02/1980\nComment: Alex Example\n"
        self.assertIn("a patient label names another person", intake.patient_gate(ocr, NAME, DOB))

    def test_a_date_shortly_after_a_dob_label_must_be_the_dob(self):
        ocr = "Patient: EXAMPLE, ALEX  DOB/Age: 05/06/1990 (36)\nComment: 01/02/1980\n"
        self.assertIn("a different date of birth next to a patient DOB label",
                      intake.patient_gate(ocr, NAME, DOB))

    def test_role_text_never_counts_for_the_patient(self):
        # Every token is present, but only inside the subscriber's segment.
        ocr = "Patient: EXAMPLE\nSubscriber: ALEX EXAMPLE  DOB: 01/02/1980\n"
        self.assertIn("patient name not found next to a patient label",
                      intake.patient_gate(ocr, NAME, DOB))

    def test_different_dob_next_to_a_patient_dob_label_fails(self):
        ocr = ("Patient: EXAMPLE, ALEX  DOB: 05/06/1990\n"
               "Comment: born 01/02/1980\n")
        self.assertIn("a different date of birth next to a patient DOB label",
                      intake.patient_gate(ocr, NAME, DOB))

    def test_name_and_dob_must_be_in_one_block(self):
        ocr = ("Patient: EXAMPLE, ALEX\nfiller\nfiller\nfiller\nfiller\n"
               "Date of Birth: 01/02/1980\n")
        self.assertEqual(intake.patient_gate(ocr, NAME, DOB),
                         ["patient name and DOB are not in the same patient block"])

    def test_patient_layouts_that_pass(self):
        layouts = {
            "colon": "Patient: EXAMPLE, ALEX    DOB: 01/02/1980",
            "no colon": "Patient Name EXAMPLE, ALEX    DOB 01/02/1980",
            "bare label": "Patient EXAMPLE, ALEX  Date of Birth 01/02/1980",
            "tabular": "Patient Name        DOB\nEXAMPLE, ALEX       01/02/1980",
            "vertical": "Patient Alex Example\nAccount Name\nDate of Birth 01/02/1980\nSex X",
            "name-led": "EXAMPLE, ALEX  DOB: 01/02/1980  Patient Report",
            "first last": "Name: Alex Example   Date of Birth: Jan 2, 1980",
            "pt label": "Pt Name: EXAMPLE, ALEX   DOB/Age: 01/02/1980 (46)",
            "pt colon": "Pt: EXAMPLE, ALEX   DOB: 01/02/1980",
            "with physician column": ("Patient Details    Physician Details\n"
                                      "EXAMPLE, ALEX  DOB: 01/02/1980   SAMPLE, JORDAN MD"),
        }
        for kind, head in layouts.items():
            with self.subTest(layout=kind):
                ocr = "ACME Reference Laboratory\n" + head + "\nCollected: 03/04/2025\n"
                self.assertEqual(intake.patient_gate(ocr, NAME, DOB), [])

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

    def test_two_up_line_needs_manual_before_the_model(self):
        ocr = lab_with_row("WBC 5.2 x10E3/uL 3.4-10.8 RBC 4.50 x10E6/uL 4.14-5.80")
        self.assertEqual(self.status(LAB_DOC, ocr), "needs-manual")

    def test_other_patient_rejected(self):
        other = LAB_OCR.replace("EXAMPLE, ALEX", "SAMPLE, JORDAN")
        self.assertEqual(self.status(LAB_DOC, other), "rejected")

    def test_unfinalized_report_needs_manual(self):
        for marker in ("PRELIMINARY", "CORRECTED", "AMENDED", "PARTIAL",
                       "Preliminary report", "Status: Corrected", "CORRECTED 03/05/2025",
                       "ACME Reference Laboratory    AMENDED", "Report Status: PARTIAL",
                       "This report has been corrected.", "Previously reported as 5.2",
                       "Results were corrected on 03/06/2025", "Specimen Status: Incomplete",
                       "Status: In Progress", "Hemoglobin A1c           Pending",
                       "PENDING", "INCOMPLETE", "Result was amended on 03/06/2025",
                       "Hemoglobin A1c Pending", "Hemoglobin A1c PENDING",
                       "Hemoglobin A1c Pending 01",
                       "This result is corrected.", "Report is amended",
                       "Results are amended"):
            with self.subTest(marker=marker):
                self.assertEqual(self.status(LAB_DOC, LAB_OCR + marker + "\n"), "needs-manual")

    def test_test_names_are_not_report_status(self):
        for line in ("PARTIAL THROMBOPLASTIN TIME", "CALCIUM, CORRECTED      9.4   mg/dL  8.6-10.3",
                     "CORRECTED CALCIUM       9.4   mg/dL  8.6-10.3",
                     "PARTIAL PRESSURE OF CO2  40   mmHg   35-45",
                     "Calcium, corrected", "Final report", "Specimen Status: Final",
                     "Pending tests are reported separately when complete.",
                     "This test is corrected for albumin",
                     "Calcium is corrected for albumin  9.4",
                     "Tests ordered: CBC, CMP; results pending",
                     "Insurance claim is pending", "Hemoglobin A1c test is pending",
                     "Calcium is amended for albumin  9.4"):
            with self.subTest(line=line):
                self.assertEqual(self.status(LAB_DOC, LAB_OCR + line + "\n"), "ok")

    def test_a_pending_line_counts_only_under_a_results_header(self):
        ocr = LAB_OCR.replace("Comprehensive Panel", "Hemoglobin A1c Pending\nComprehensive Panel")
        self.assertEqual(self.status(LAB_DOC, ocr), "ok")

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

    def test_import_cap_live(self):
        sc, _, _, llm = self.scanner({1: LAB_OCR, 2: LAB_OCR}, max_imports_per_run=1,
                                     dry_run=False)
        outs, _ = sc.run([LAB_DOC, dict(LAB_DOC, id=2)])
        self.assertEqual([o.status for o in outs], ["imported", "deferred"])
        self.assertEqual(outs[1].reason, "per-run import cap")
        self.assertEqual(llm.calls, 1)

    def test_dry_run_reports_every_would_import(self):
        sc, _, _, llm = self.scanner({1: LAB_OCR, 2: LAB_OCR, 3: LAB_OCR},
                                     max_imports_per_run=1, max_docs_per_run=2)
        outs, _ = sc.run([LAB_DOC, dict(LAB_DOC, id=2), dict(LAB_DOC, id=3)])
        self.assertEqual([o.status for o in outs], ["would-import", "would-import", "deferred"])
        self.assertEqual(outs[2].reason, "per-run extraction cap")
        self.assertEqual(llm.calls, 2)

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

    def test_unknown_document_kind_is_never_echoed(self):
        sc, _, _, _ = self.scanner({1: LAB_OCR},
                                   llm=FakeLLM(dict(LAB_EXTRACTION, document_kind="bloodwork!")))
        outs, _ = sc.run([LAB_DOC])
        self.assertEqual(outs[0].status, "needs-manual")
        self.assertNotIn("bloodwork", outs[0].reason)

    def test_untyped_but_already_imported(self):
        sc, h, pl, llm = self.scanner({})
        h.linked = {"3"}
        outs, _ = sc.run([{"id": 3, "document_type": None, "correspondent": 20}])
        self.assertEqual(outs[0].status, "already-imported")
        self.assertEqual((pl.fetched, llm.calls), ([], 0))

    def test_partial_write_needs_manual_on_every_run(self):
        for _ in range(2):
            sc, h, pl, llm = self.scanner({1: LAB_OCR})
            h.orphans = {"1": [500]}
            outs, _ = sc.run([LAB_DOC])
            self.assertEqual((outs[0].status, outs[0].reason),
                             ("needs-manual", intake.PARTIAL_WRITE))
            self.assertIn("lab-result 500", outs[0].detail[0])
            self.assertEqual((pl.fetched, llm.calls), ([], 0))

    def test_time_budget_defers(self):
        now = [0.0]
        sc, _, _, llm = self.scanner({1: LAB_OCR, 2: LAB_OCR}, time_budget_s=200)
        sc.clock = lambda: now[0]
        llm_chat = llm.chat_json

        def slow(*a, **kw):
            now[0] += 150
            return llm_chat(*a, **kw)
        llm.chat_json = slow
        outs, _ = sc.run([LAB_DOC, dict(LAB_DOC, id=2)])
        self.assertEqual([o.status for o in outs], ["would-import", "deferred"])
        self.assertEqual(outs[1].reason, "run time budget")
        self.assertEqual(llm.calls, 1)


class ResultCacheTest(NoNetworkCase):
    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "state.json")

    def run_once(self, ocr=LAB_OCR, llm=None, code="c1", config="", **cfg):
        pl = FakePaperless({1: ocr})
        h = FakeMedikeep(paperless=pl)
        llm = llm or FakeLLM(dict(LAB_EXTRACTION, document_kind="visit_note"))
        cache = intake.ResultCache(self.path, code_hash=code, config_hash=config)
        sc = intake.Scanner(make_cfg(**cfg), pl, llm, [h], cache=cache)
        outs, _ = sc.run([LAB_DOC])
        self.deferred_runs = sc.deferred_runs
        return outs[0], llm

    def test_config_change_misses(self):
        self.run_once(config="a")
        _, llm = self.run_once(config="a")
        self.assertEqual(llm.calls, 0)
        _, llm = self.run_once(config="b")
        self.assertEqual(llm.calls, 1)

    def test_config_hash_covers_patient_model_and_filters_and_stores_no_value(self):
        env = {"PATIENT_NAME": "Alex Example", "PATIENT_DOB": "1980-01-02",
               "MEDICAL_DOC_TYPE_IDS": "10"}
        base = intake.config_hash(env, make_cfg())
        for change in ({"PATIENT_NAME": "Sam Example"}, {"PATIENT_DOB": "1980-01-03"},
                       {"MEDICAL_DOC_TYPE_IDS": "10,11"}, {"COMPLETE_ORDERED_PLACEHOLDERS": "true"}):
            with self.subTest(change=change):
                self.assertNotEqual(intake.config_hash(dict(env, **change), make_cfg()), base)
        self.assertNotEqual(intake.config_hash(env, make_cfg(llm_model="fast")), base)
        self.assertNotEqual(intake.config_hash(env, make_cfg(expected_model="x")), base)
        self.run_once(config=base)
        with open(self.path) as f:
            raw = f.read()
        self.assertNotIn("Example", raw)
        self.assertNotIn("1980", raw)

    def test_model_rejection_is_retried_before_it_is_cached(self):
        bad = intake.Unhandled("rejected", "model reply is not valid JSON")
        for n in range(intake.ResultCache.MODEL_RETRIES):
            out, llm = self.run_once(llm=FakeLLM(exc=bad))
            self.assertEqual((out.status, llm.calls), ("rejected", 1), n)
        out, llm = self.run_once(llm=FakeLLM(exc=bad))
        self.assertEqual((out.status, llm.calls), ("rejected", 0))
        self.assertIn("cached", out.reason)

    def test_model_out_of_scope_is_retried_before_it_is_cached(self):
        non_record = dict(LAB_EXTRACTION, document_kind="non_record")
        for n in range(intake.ResultCache.MODEL_RETRIES):
            out, llm = self.run_once(llm=FakeLLM(non_record))
            self.assertEqual((out.status, llm.calls, out.model_originated),
                             ("out-of-scope", 1, True), n)
        out, llm = self.run_once(llm=FakeLLM(non_record))
        self.assertEqual((out.status, llm.calls), ("out-of-scope", 0))
        self.assertIn("cached", out.reason)

    def test_verify_gate_rejection_is_retried(self):
        wrong = copy.deepcopy(LAB_EXTRACTION)
        wrong["panels"][0]["results"][0]["value"] = "999"
        out, _ = self.run_once(llm=FakeLLM(wrong))
        self.assertEqual(out.status, "rejected")
        _, llm = self.run_once(llm=FakeLLM(wrong))
        self.assertEqual(llm.calls, 1)

    def test_consecutive_model_unavailable_runs_are_counted(self):
        down = intake.LLMUnavailable("served by an unexpected model")
        for n in (1, 2, 3):
            out, _ = self.run_once(llm=FakeLLM(exc=down))
            self.assertEqual((out.status, out.reason, self.deferred_runs),
                             ("deferred", intake.MODEL_UNAVAILABLE, n))
        self.assertEqual(out.detail, ["a fallback model answered"])
        cfg = make_cfg()
        self.assertEqual(intake.exit_code(False, 2, cfg), 0)
        self.assertEqual(intake.exit_code(False, 3, cfg), 1)
        self.assertEqual(intake.exit_code(False, 1, make_cfg(max_deferred_runs=1)), 1)
        self.assertEqual(intake.exit_code(True, 0, cfg), 1)
        # A run that reaches the model again resets the count; the meta
        # entry is never read as a document.
        out, _ = self.run_once()
        self.assertEqual((out.status, self.deferred_runs), ("needs-manual", 0))
        with open(self.path) as f:
            self.assertEqual(json.load(f)["_meta"], {"consecutive_deferred": 0})

    def test_terminal_outcome_is_cached(self):
        first, llm1 = self.run_once()
        self.assertEqual((first.status, llm1.calls), ("needs-manual", 1))
        second, llm2 = self.run_once()
        self.assertEqual((second.status, llm2.calls), ("needs-manual", 0))
        self.assertIn("cached", second.reason)

    def test_changed_ocr_or_code_misses(self):
        self.run_once()
        _, llm = self.run_once(ocr=LAB_OCR + "page 2\n")
        self.assertEqual(llm.calls, 1)
        _, llm = self.run_once(code="c2")
        self.assertEqual(llm.calls, 1)

    def test_would_import_and_deferred_are_not_cached(self):
        self.run_once(llm=FakeLLM(LAB_EXTRACTION))
        _, llm = self.run_once(llm=FakeLLM(LAB_EXTRACTION))
        self.assertEqual(llm.calls, 1)
        self.run_once(llm=FakeLLM(exc=intake.LLMUnavailable("down")))
        _, llm = self.run_once()
        self.assertEqual(llm.calls, 1)

    def test_force_bypasses_the_cache(self):
        self.run_once()
        pl = FakePaperless({1: LAB_OCR})
        h = FakeMedikeep(paperless=pl)
        llm = FakeLLM(dict(LAB_EXTRACTION, document_kind="visit_note"))
        sc = intake.Scanner(make_cfg(), pl, llm, [h],
                            cache=intake.ResultCache(self.path, code_hash="c1"))
        sc.run([LAB_DOC], force=True)
        self.assertEqual(llm.calls, 1)

    def test_corrupt_or_missing_state_fails_open(self):
        with open(self.path, "w") as f:
            f.write("{not json")
        out, llm = self.run_once()
        self.assertEqual(llm.calls, 1)
        self.assertEqual(out.status, "needs-manual")
        self.assertEqual(intake.ResultCache("", code_hash="c1").get(1, "x"), None)

    def test_save_is_atomic_and_leaves_no_temp_files(self):
        self.run_once()
        self.assertEqual(os.listdir(self.tmp.name), ["state.json"])


class LLMTest(unittest.TestCase):
    def llm(self):
        return intake.LLM("http://llm.invalid/v1", "strong", 5, expected_model="qwen3.6-35b-a3b")

    def call(self, resp=None, exc=None, headers=None):
        def fake(*a, **kw):
            if exc:
                raise exc
            return (resp, headers or {}) if kw.get("with_headers") else resp
        with mock.patch.object(intake, "http_json", fake):
            return self.llm().chat_json("sys", "user")

    @staticmethod
    def reply(content, model="hosted_vllm/qwen3.6-35b-a3b"):
        return {"model": model, "choices": [{"message": {"content": content}}]}

    def test_good_reply(self):
        self.assertEqual(self.call(self.reply('{"a": 1}')), {"a": 1})
        self.assertEqual(self.call(self.reply('{"a": 1}', model="qwen3.6-35b-a3b")), {"a": 1})

    def test_unavailable(self):
        for status in (None, 500, 502, 503, 408, 429):
            with self.subTest(status=status):
                with self.assertRaises(intake.LLMUnavailable):
                    self.call(exc=intake.HttpError("POST", "http://llm.invalid/x", status))

    def test_4xx_is_a_per_document_reject(self):
        for status in (400, 413, 422):
            with self.subTest(status=status):
                with self.assertRaises(intake.Unhandled) as cm:
                    self.call(exc=intake.HttpError("POST", "http://llm.invalid/x", status))
                self.assertEqual(cm.exception.status, "rejected")

    def test_unparseable_and_malformed_reject(self):
        for resp in (self.reply("no json here"), {"model": "qwen3.6-35b-a3b"},
                     {"model": "qwen3.6-35b-a3b", "choices": []}):
            with self.subTest(resp=resp):
                with self.assertRaises(intake.Unhandled) as cm:
                    self.call(resp)
                self.assertEqual(cm.exception.status, "rejected")

    def test_fallback_model_is_unavailable(self):
        for model in ("ollama/qwen2.5:7b", None, ""):
            with self.subTest(model=model):
                with self.assertRaises(intake.LLMUnavailable):
                    self.call(self.reply('{"a": 1}', model=model))

    def test_litellm_alias_reply_uses_served_model_header(self):
        # LiteLLM answers with the alias in the body; the header names the leg.
        primary = {"x-litellm-model-name": "openai/qwen3.6-35b-a3b",
                   "x-litellm-attempted-fallbacks": "0"}
        self.assertEqual(self.call(self.reply('{"a": 1}', model="strong"), headers=primary),
                         {"a": 1})
        for hdrs in ({"x-litellm-model-name": "ollama_chat/qwen2.5:7b",
                      "x-litellm-attempted-fallbacks": "1"},
                     {"x-litellm-model-name": "openai/qwen3.6-35b-a3b",
                      "x-litellm-attempted-fallbacks": "1"},
                     {}):
            with self.subTest(hdrs=hdrs):
                with self.assertRaises(intake.LLMUnavailable):
                    self.call(self.reply('{"a": 1}', model="strong"), headers=hdrs)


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

    def stored_components(self) -> list[dict]:
        h = FakeMedikeep()
        self.run_live(h)
        return h.store_comps[h.store_results[0]["id"]]

    def with_existing(self, comps: list[dict]) -> FakeMedikeep:
        h = FakeMedikeep()
        h.lab_results = [{"id": 7, "completed_date": "2025-03-04T00:00:00",
                          "test_code": "123456", "status": "completed"}]
        h.store_comps[7] = comps
        return h

    def test_duplicate_panel_is_not_rewritten(self):
        h = self.with_existing(self.stored_components())
        outs, _ = self.run_live(h)
        self.assertEqual(outs[0].status, "duplicate")
        self.assertEqual({m for m, _ in h.calls}, {"GET"})

    def test_duplicate_panel_that_differs_needs_manual(self):
        comps = self.stored_components()
        for change in ("value", "drop", "extra"):
            with self.subTest(change=change):
                c = copy.deepcopy(comps)
                if change == "value":
                    c[0]["value"] = 106.0
                elif change == "drop":
                    c.pop()
                else:
                    c.append(dict(c[0], test_name="Potassium"))
                h = self.with_existing(c)
                outs, _ = self.run_live(h)
                self.assertEqual((outs[0].status, outs[0].reason),
                                 ("needs-manual", "duplicate panel differs from the existing record"))
                self.assertEqual({m for m, _ in h.calls}, {"GET"})

    def test_failed_link_reports_the_in_flight_record(self):
        h = FakeMedikeep()
        orig = h._api

        def api(method, path, body=None):
            if path.endswith("/link-paperless"):
                raise intake.HttpError(method, "http://m.invalid" + path, 502)
            return orig(method, path, body)
        h._api = api
        outs, fault = self.run_live(h)
        self.assertTrue(fault)
        self.assertIn("in flight: lab-result 500", outs[0].detail[0])
        self.assertNotIn("1", h.linked)

    def test_own_source_note_without_link_is_an_orphan(self):
        h = FakeMedikeep()
        h.store_results = [
            {"id": 500, "notes": "Source: Paperless 1 https://paperless.invalid/documents/1/details "
                                 "(imported by paperless-intake)"},
            {"id": 501, "notes": "Source: Paperless 2 https://paperless.invalid/documents/2/details "
                                 "(imported by paperless-intake)"},
            {"id": 502, "notes": "see Paperless doc #3"},
        ]
        h.store_files = {501: [{"paperless_document_id": "2"}]}
        h.refresh()
        self.assertFalse(h.already_imported(LAB_DOC))
        self.assertIn("lab-result 500", h.partial_write(LAB_DOC))
        self.assertTrue(h.already_imported(dict(LAB_DOC, id=2)))
        self.assertIsNone(h.partial_write(dict(LAB_DOC, id=2)))
        self.assertTrue(h.already_imported(dict(LAB_DOC, id=3)))

    # -- an earlier import of the same draw under another panel name ----------
    CONFLICT = ("needs-manual", "possible earlier import of this report")
    OWN_NOTE = ("Source: Paperless 2 https://paperless.invalid/documents/2/details "
                "(imported by paperless-intake)")
    ALT_NAME = "Metabolic Results"

    def near(self, record_id: int, **kw) -> dict:
        return dict({"id": record_id, "completed_date": "2025-03-04", "status": "completed",
                     "test_code": None, "test_name": "Example draw, all results",
                     "notes": "entered by hand"}, **kw)

    @staticmethod
    def same_components() -> list[dict]:
        return [intake.build_component(r, i + 1)
                for i, r in enumerate(LAB_EXTRACTION["panels"][0]["results"])]

    @classmethod
    def other_components(cls) -> list[dict]:
        """Another report: other test names AND other results."""
        return [dict(c, test_name="Widget Index %d" % i,
                     value=None if c.get("value") is None else c["value"] + 1000,
                     textual_value=c.get("textual_value") and "Example text")
                for i, c in enumerate(cls.same_components())]

    def job_record(self, h: FakeMedikeep, record_id: int, comps: list[dict], **kw) -> None:
        """A record this job wrote from doc 2: its Source note plus the link."""
        h.lab_results.append(self.near(record_id, **dict(
            {"test_name": "Other Panel", "test_code": "999999", "notes": self.OWN_NOTE}, **kw)))
        h.store_comps[record_id] = comps
        h.store_files[record_id] = [{"paperless_document_id": "2"}]

    def renamed(self) -> tuple[str, dict]:
        """The same report printed under another panel name, with no code."""
        ocr = LAB_OCR.replace("Comprehensive Panel    Test Code 123456", self.ALT_NAME)
        ex = copy.deepcopy(LAB_EXTRACTION)
        ex["panels"][0].update(panel_name=self.ALT_NAME, test_code=None)
        return ocr, ex

    def run_one(self, h: FakeMedikeep, ocr: str = LAB_OCR, ex: dict = LAB_EXTRACTION,
                dry_run: bool = False):
        h.paperless = FakePaperless({1: ocr})
        sc = intake.Scanner(make_cfg(dry_run=dry_run), h.paperless, FakeLLM(ex), [h])
        return sc.run([LAB_DOC])

    def assert_conflict(self, h: FakeMedikeep, outs) -> None:
        self.assertEqual((outs[0].status, outs[0].reason), self.CONFLICT)
        self.assertEqual(h.store_results, [])
        self.assertNotIn("POST", {m for m, _ in h.calls})

    def test_hand_record_near_the_draw_needs_manual(self):
        # Entered by hand under a free-form name with no code, so no panel
        # matches it. Same date, the report date days later, the window's edge
        # (7 days) and a timestamp with an offset all count as near.
        for date in ("2025-03-04", "2025-03-04T00:00:00", "2025-03-06", "2025-02-25",
                     "2025-03-11", "2025-03-03T23:00:00-05:00"):
            for dry_run in (False, True):
                with self.subTest(date=date, dry_run=dry_run):
                    h = FakeMedikeep()
                    h.lab_results = [self.near(9, completed_date=date)]
                    outs, fault = self.run_one(h, dry_run=dry_run)
                    self.assertFalse(fault)
                    self.assert_conflict(h, outs)
                    self.assertIn("lab-result 9", outs[0].detail[-1])

    def test_hand_record_outside_the_window_or_cancelled_does_not_block(self):
        for rec in (self.near(9, completed_date="2025-03-12"),
                    self.near(9, completed_date="2025-02-24"),
                    self.near(9, status="cancelled")):
            with self.subTest(rec=rec):
                h = FakeMedikeep()
                h.lab_results = [rec]
                outs, _ = self.run_one(h)
                self.assertEqual(outs[0].status, "imported")

    def test_job_record_with_the_same_results_under_another_name_needs_manual(self):
        # This job imported the report from one copy; another copy prints the
        # panel under another name with no code (portal copy, re-issue).
        # An empty date fails closed: this job always writes one.
        for date in ("2025-03-04", None):
            with self.subTest(date=date):
                h = FakeMedikeep()
                self.job_record(h, 9, self.same_components(), completed_date=date)
                ocr, ex = self.renamed()
                outs, _ = self.run_one(h, ocr, ex)
                self.assert_conflict(h, outs)
                self.assertIn("already holds 3", outs[0].detail[-1])

    def test_own_note_without_its_link_or_not_on_its_own_line_is_a_hand_record(self):
        # Disjoint results, so only the "written by this job" proof differs.
        other = [dict(c, test_name="Widget Index") for c in self.same_components()[:1]]
        for notes, files in ((self.OWN_NOTE, []),
                             ("copied: " + self.OWN_NOTE, [{"paperless_document_id": "2"}]),
                             (self.OWN_NOTE, [{"paperless_document_id": "3"}])):
            with self.subTest(notes=notes, files=files):
                h = FakeMedikeep()
                self.job_record(h, 9, other, notes=notes)
                h.store_files[9] = files
                outs, _ = self.run_one(h)
                self.assert_conflict(h, outs)

    def test_different_report_from_the_same_draw_still_imports(self):
        # This job's own record from another report of the same draw holds
        # other results, so this one is not a copy of it.
        h = FakeMedikeep()
        self.job_record(h, 9, self.other_components())
        outs, fault = self.run_one(h)
        self.assertFalse(fault)
        self.assertEqual(outs[0].status, "imported")
        self.assertEqual(len(h.store_results), 1)

    def test_ordered_placeholder_without_results_does_not_block(self):
        h = FakeMedikeep()
        h.lab_results = [self.near(9, status="ordered", completed_date=None, test_code="999999")]
        outs, _ = self.run_one(h)
        self.assertEqual(outs[0].status, "imported")

    # -- round 2 ---------------------------------------------------------------
    def test_hand_record_without_a_date_counts_only_when_it_holds_results(self):
        for date in (None, "", "not a date"):
            for comps in ([], self.other_components()[:1]):
                with self.subTest(date=date, components=len(comps)):
                    h = FakeMedikeep()
                    h.lab_results = [self.near(9, completed_date=date)]
                    h.store_comps[9] = comps
                    outs, _ = self.run_one(h)
                    if comps:
                        self.assert_conflict(h, outs)
                    else:
                        self.assertEqual(outs[0].status, "imported")

    def test_job_record_for_another_collection_date_does_not_block(self):
        # A repeat draw days apart: this job's record is for another date and
        # holds other values. A hand record on that date still blocks.
        for date in ("2025-03-01", "2025-03-06"):
            with self.subTest(date=date, writer="job"):
                h = FakeMedikeep()
                self.job_record(h, 9, self.other_components(), completed_date=date)
                outs, _ = self.run_one(h, *self.renamed())
                self.assertEqual(outs[0].status, "imported")
            with self.subTest(date=date, writer="hand"):
                h = FakeMedikeep()
                h.lab_results = [self.near(9, completed_date=date)]
                outs, _ = self.run_one(h)
                self.assert_conflict(h, outs)

    def test_job_record_sharing_two_result_unit_pairs_needs_manual(self):
        # The same results stored under other test names (abbreviated, or a
        # suffix such as ", SERUM"). One shared pair is a coincidence.
        same = self.same_components()
        for label, comps, want in (
                ("abbreviated", [dict(c, test_name=n) for c, n in
                                 zip(same, ("Glucose, Fasting", "Na", "Widget Ab"))], "conflict"),
                ("suffixed", [dict(c, test_name=c["test_name"].upper() + ", SERUM")
                              for c in same], "conflict"),
                ("one pair", [dict(o, value=s.get("value"), unit=s.get("unit"))
                              if i == 0 else o
                              for i, (o, s) in enumerate(zip(self.other_components(), same))],
                 "imported")):
            with self.subTest(label=label):
                h = FakeMedikeep()
                self.job_record(h, 9, comps)
                outs, _ = self.run_one(h, *self.renamed())
                if want == "conflict":
                    self.assert_conflict(h, outs)
                    self.assertIn("2 of its values", outs[0].detail[-1])
                else:
                    self.assertEqual(outs[0].status, "imported")

    def test_job_record_without_components_needs_manual(self):
        h = FakeMedikeep()
        self.job_record(h, 9, [])
        outs, _ = self.run_one(h, *self.renamed())
        self.assert_conflict(h, outs)
        self.assertIn("holds no components", outs[0].detail[-1])

    def test_job_note_ending_in_crlf_is_written_by_this_job(self):
        h = FakeMedikeep()
        self.job_record(h, 9, self.other_components(), notes=self.OWN_NOTE + "\r\n")
        outs, _ = self.run_one(h)
        self.assertEqual(outs[0].status, "imported")

    def test_canceled_spelling_is_ignored_like_cancelled(self):
        h = FakeMedikeep()
        h.lab_results = [self.near(9, status="canceled")]
        outs, _ = self.run_one(h)
        self.assertEqual(outs[0].status, "imported")

    # -- round 3 ---------------------------------------------------------------
    @staticmethod
    def result(name: str, value: str, units: str | None = None) -> dict:
        return {"test_name": name, "value": value, "units": units, "ref_range": None,
                "flag": None, "category": "chemistry"}

    def conflicts_for(self, h: FakeMedikeep, results: list[dict]) -> list[str]:
        """The earlier-import check alone, for a document holding these rows."""
        ex = copy.deepcopy(LAB_EXTRACTION)
        ex["panels"][0].update(panel_name="Renamed Panel", test_code=None, results=results)
        steps = h.plan(LAB_DOC, ex)
        return h._same_draw_conflicts(steps, [s for s in steps if s["action"] != "duplicate"])

    def job_record_of(self, h: FakeMedikeep, results: list[dict], **kw) -> None:
        self.job_record(h, 9, [intake.build_component(r, i + 1) for i, r in enumerate(results)],
                        **kw)

    def test_job_record_for_another_date_with_mostly_the_same_values_needs_manual(self):
        # The same report imported under a mis-read date: a repeat draw would
        # have other values. Half the values or fewer is not "most".
        for date in ("2025-03-03", "2025-03-06"):
            with self.subTest(date=date):
                h = FakeMedikeep()
                self.job_record(h, 9, self.same_components(), completed_date=date)
                outs, _ = self.run_one(h, *self.renamed())
                self.assert_conflict(h, outs)
                self.assertIn("check the collection date", outs[0].detail[-1])
        h = FakeMedikeep()
        same, other = self.same_components(), self.other_components()
        self.job_record(h, 9, [same[0], other[1]], completed_date="2025-03-03")
        outs, _ = self.run_one(h, *self.renamed())
        self.assertEqual(outs[0].status, "imported")

    def test_values_are_distinct_numeric_pairs_with_a_unit(self):
        # Word results and a repeated value are not evidence of the same report.
        r = self.result
        for label, stored, doc in (
                ("word results", [r("Urine Protein", "Negative"), r("Urine Glucose", "Negative"),
                                  r("Ketones", "Negative")],
                 [r("Surface Antigen", "Negative"), r("Titer", "12", "IU/L")]),
                ("one value twice", [r("Neutrophils %", "60", "%"), r("Basophils %", "1", "%"),
                                     r("Eosinophils %", "1", "%")],
                 [r("Reticulocytes %", "1", "%"), r("Widget Mass", "9", "g")]),
                ("no unit", [r("Ratio A", "2.5"), r("Ratio B", "1.1")],
                 [r("Ratio C", "2.5"), r("Ratio D", "1.1")])):
            with self.subTest(label=label):
                h = FakeMedikeep()
                self.job_record_of(h, stored)
                self.assertEqual(self.conflicts_for(h, doc), [])

    def test_value_pairs_casefold_units_and_comparator_spacing(self):
        r = self.result
        for label, stored, doc in (
                ("unit case", [r("GLU", "105", "mg/dl"), r("NA", "140", "mmol/l")],
                 [r("Glucose", "105", "mg/dL"), r("Sodium", "140", "mmol/L")]),
                ("comparator spacing", [r("A1", "< 1", "mg/L"), r("A2", ">= 0.5", "mg/L")],
                 [r("B1", "<1", "mg/L"), r("B2", ">=0.5", "mg/L")])):
            with self.subTest(label=label):
                h = FakeMedikeep()
                self.job_record_of(h, stored)
                found = self.conflicts_for(h, doc)
                self.assertEqual(len(found), 1)
                self.assertIn("2 of its values", found[0])

    def test_a_stored_value_that_is_not_a_number_is_not_a_value(self):
        # Never raise on stored data: an exception message would carry the
        # result into the Job log. The record still counts by its other values.
        r = self.result
        for bad in ("1,050", "n/a", "", [1], {"v": 1}):
            with self.subTest(bad=bad):
                h = FakeMedikeep()
                self.job_record_of(h, [r("GLU", "105", "mg/dL"), r("NA", "140", "mmol/L"),
                                       r("CL", "101", "mmol/L")])
                h.store_comps[9][2]["value"] = bad
                found = self.conflicts_for(h, [r("Glucose", "105", "mg/dL"),
                                               r("Sodium", "140", "mmol/L")])
                self.assertEqual(len(found), 1)
                self.assertIn("2 of its values", found[0])
                self.assertIsNone(intake.MedikeepLabHandler._value_key(
                    {"result_type": "quantitative", "value": bad, "unit": "mg/dL"}))

    def test_matched_duplicate_beside_a_hand_record_stays_duplicate(self):
        # Every panel is already present: nothing would be written, so an
        # unrelated record near the draw does not turn it into needs-manual.
        h = self.with_existing(self.stored_components())
        h.lab_results.append(self.near(9))
        outs, _ = self.run_live(h)
        self.assertEqual(outs[0].status, "duplicate")
        self.assertEqual({m for m, _ in h.calls}, {"GET"})

    def test_renamed_second_copy_in_the_same_run_needs_manual(self):
        # One run, two unlinked copies of one report; the second prints the
        # panel under another name. _read_back() reloads what the first wrote.
        ocr2, ex2 = self.renamed()

        class Replies(FakeLLM):
            def chat_json(self, system, user):
                self.calls += 1
                return copy.deepcopy((LAB_EXTRACTION, ex2)[self.calls - 1])
        h = FakeMedikeep()
        h.paperless = FakePaperless({1: LAB_OCR, 2: ocr2})
        sc = intake.Scanner(make_cfg(dry_run=False), h.paperless, Replies(), [h])
        outs, fault = sc.run([LAB_DOC, dict(LAB_DOC, id=2)])
        self.assertFalse(fault)
        self.assertEqual([(o.status, o.reason) for o in outs][1], self.CONFLICT)
        self.assertEqual(outs[0].status, "imported")
        self.assertEqual(sum(1 for m, p in h.calls if m == "POST" and p == "/lab-results/"), 1)

    def test_second_copy_of_a_report_in_the_same_run_is_not_rewritten(self):
        # Two unlinked documents carrying the same report, processed in one
        # run: the second must match what the first just wrote. _read_back()
        # reloads lab_results after every write; this pins that behaviour.
        h = FakeMedikeep()
        h.paperless = FakePaperless({1: LAB_OCR, 2: LAB_OCR})
        sc = intake.Scanner(make_cfg(dry_run=False), h.paperless,
                            FakeLLM(LAB_EXTRACTION), [h])
        outs, fault = sc.run([LAB_DOC, dict(LAB_DOC, id=2)])
        self.assertFalse(fault)
        self.assertEqual([o.status for o in outs], ["imported", "duplicate"])
        self.assertEqual(len(h.store_results), 1)
        self.assertEqual(sum(1 for m, p in h.calls if m == "POST" and p == "/lab-results/"), 1)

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

    def test_model_out_of_scope_from_a_lab_is_shown(self):
        model = [intake.Outcome(1, "medikeep", "out-of-scope", "not a medical record",
                                model_originated=True)]
        body = self.render(model, {1: LAB_DOC})
        self.assertIsNotNone(body)
        self.assertIn("out-of-scope", body)
        plain = [intake.Outcome(1, "medikeep", "out-of-scope", "unchanged since last run")]
        self.assertIsNone(self.render(plain, {1: LAB_DOC}))

    def test_partial_write_is_always_shown(self):
        old = dict(LAB_DOC, added="2024-01-01T00:00:00+00:00")
        outs = [intake.Outcome(1, "medikeep", "needs-manual", intake.PARTIAL_WRITE,
                               detail=["lab-result 500 has no link"])]
        body = self.render(outs, {1: old})
        self.assertIsNotNone(body)
        self.assertIn("lab-result 500", body)

    def test_deferred_count_is_shown(self):
        outs = [intake.Outcome(1, "medikeep", "would-import"),
                intake.Outcome(2, "medikeep", "deferred", "per-run extraction cap"),
                intake.Outcome(3, "medikeep", "deferred", "run time budget")]
        body = self.render(outs, {1: LAB_DOC, 2: LAB_DOC, 3: LAB_DOC})
        self.assertIn("Deferred to a later run: 2", body)

    def test_model_unavailable_always_mails(self):
        old = dict(LAB_DOC, added="2024-01-01T00:00:00+00:00")
        outs = [intake.Outcome(1, "-", "deferred", intake.MODEL_UNAVAILABLE,
                               detail=["a fallback model answered"])]
        body = intake.render_email(outs, {1: old}, make_cfg(), self.NOW, FakePaperless({}),
                                   deferred_runs=2)
        self.assertIsNotNone(body)
        self.assertIn("a fallback model answered", body)
        self.assertIn("Consecutive runs stopped this way: 2; the job fails at 3", body)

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
