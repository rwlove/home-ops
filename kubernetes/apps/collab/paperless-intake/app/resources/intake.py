#!/usr/bin/env python3
"""paperless-intake: import Paperless document CONTENT into the backend that owns it.

A document filed in Paperless is not "done" until its content lives in the agent
backend that owns that domain (labs in Medikeep, vehicle service in LubeLogger,
...). This job scans Paperless on a schedule and closes that gap.

Generic scanner core (this file, top half):
  * polls Paperless for documents added inside a look-back window;
  * dispatches each document to the first handler whose filter matches it;
  * per-run caps on extractions and imports, DRY_RUN (default ON);
  * one notify-mcp email per run that has something new; silent otherwise;
  * deterministic verify-gate helpers shared by every handler.

Handler interface (one per backend). Each handler implements:
  matches(doc)                  -> metadata filter (doc type / correspondent / tag ids)
  already_imported(doc)         -> backend-side idempotency check by Paperless doc id
  precheck(doc, ocr)            -> deterministic gates BEFORE any model call
  extract(doc, ocr, llm)        -> structured extraction from the LOCAL model only
  verify(extraction, ocr)       -> deterministic: every value verbatim in the OCR
  write(doc, extraction, ...)   -> append-only write + read-back, link by doc id

Only the Medikeep lab-result handler exists today. Untyped documents are never
imported (reported as needs-triage unless a handler already holds them), and typed documents no handler claims are
reported as unowned counts, so the gap stays visible.

Medikeep handler configuration (env; ids are Paperless ids, comma separated):
  MEDICAL_DOC_TYPE_IDS          doc types that are medical on their own. Generic
                                types (e.g. "Order") are left OUT, so they match
                                only via a medical correspondent.
  MEDICAL_CORRESPONDENT_IDS     correspondents whose documents are medical.
  MEDICAL_LAB_CORRESPONDENT_IDS the laboratories. Only lab-report-shaped documents
                                from these are auto-imported; every other medical
                                document is needs-manual. Unset = nothing imports.
  MEDICAL_MANUAL_DOC_TYPE_IDS   medical types that always need a human.
  PATIENT_NAME / PATIENT_DOB    the patient gate (from the ExternalSecret only).
  COMPLETE_ORDERED_PLACEHOLDERS fill an existing "ordered" lab-result (default off).
Documents with checkbox or yes/no option markers are forms: their OCR lists every
option, ticked or not, so they are needs-manual and never sent to the model.

Safety rails (no-fabrication prime directive):
  * Extraction runs only on the in-cluster model behind LiteLLM. Document content
    never goes to a remote model.
  * The verify gate is column-aware. Column order comes from the results-table
    header (Result / Flag / Units / Reference). A row must START with the test
    name (word-bounded; a longer extracted name that also fits the line wins),
    and the extracted value must be the FIRST number after the name, with no
    sign token (- − ~ ...) before it. The flag must be one of H L A HH LL C *
    and sit between value and units; units match as whole tokens. A wrapped row
    is accepted only when the name line holds nothing else and the next line
    is just value [flag] [units] [range]. Column-wise OCR (names in one block,
    values in another) is rejected, and so is any numeric result row the
    extraction left out. Any failure rejects the WHOLE document.
  * Patient gate: our name AND DOB must each sit next to a Patient / Pt /
    Name / DOB label (DOB matched as a whole token), and no patient label may
    name someone else. Preliminary / corrected / amended / partial /
    incomplete / pending reports, a duplicate panel whose values differ
    from the stored record, and a possible earlier import (a lab-result no
    panel matched: one this job wrote on the collection date that holds no
    components, a shared test name or two shared values; one this job wrote
    within 7 days whose values are mostly this document's; or any other
    record within 7 days of it) are needs-manual. The collection date must be
    printed next to a Collected / Collection / Drawn label.
  * Only the expected primary model may answer: a reply served by a fallback
    leg, a connection error, timeout or 5xx stops the run (deferred). A 4xx or
    an unparseable reply rejects just that document.
  * Writes are append-only. Nothing is ever deleted. The PDF is never re-uploaded
    (Medikeep attachments are Paperless-backed): the record is linked by id.
    A write that fails midway names the lab-result id it left behind, and a
    record carrying this job's Source note without the Paperless link is
    reported needs-manual on every run until a human resolves it.
  * Terminal outcomes (rejected, duplicate, out-of-scope, needs-manual) are
    cached by doc id + sha256(code, config hash, OCR) in STATE_PATH so an
    unchanged document is not re-extracted daily. A model rejection or a
    model "not a medical record" answer is cached only after MODEL_RETRIES
    runs agree. The cache holds no document content.
  * TIME_BUDGET_S: no new extraction starts once less than LLM_TIMEOUT + 60 s
    of the budget is left (keep it under activeDeadlineSeconds). Dry run
    reports every would-import; MAX_DOCS_PER_RUN still bounds extractions.
  * Logs carry counts and Paperless doc ids only, never document content. Values
    appear only in the notify-mcp email (a private, recipient-locked sink).

Exit codes: 0 on every designed path, including "nothing to do" and "model
unreachable". 1 only on a real fault (bad config, backend auth failure, or a
read-back mismatch after a write).
"""
from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import hashlib
import json
import logging
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

LOG = logging.getLogger("paperless-intake")


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

def _ids(raw: str | None) -> frozenset[int]:
    """Parse a comma/space separated id list. Empty or unset means no ids."""
    out = set()
    for part in re.split(r"[,\s]+", raw or ""):
        if part.strip():
            out.add(int(part))
    return frozenset(out)


_ON, _OFF = ("true", "1", "yes", "on"), ("false", "0", "no", "off")


def _flag(name: str, default: bool, env: dict | None = None) -> bool:
    """Boolean knob. Only an explicit true/1/yes/on or false/0/no/off counts;
    unset, EMPTY or anything else means the default. So an empty or mistyped
    DRY_RUN can never silently enable writes."""
    raw = ((os.environ if env is None else env).get(name) or "").strip().lower()
    if raw in _ON:
        return True
    if raw in _OFF:
        return False
    return default


@dataclasses.dataclass(frozen=True)
class Config:
    paperless_url: str
    paperless_token: str
    paperless_public_url: str
    llm_url: str
    llm_model: str
    llm_timeout: int
    notify_url: str
    notify_agent: str
    dry_run: bool
    lookback_days: int
    report_new_hours: int
    max_docs_per_run: int
    max_imports_per_run: int
    max_ocr_chars: int
    # Stop STARTING extractions once less than llm_timeout + 60 s of this
    # budget is left. Keep it under the CronJob's activeDeadlineSeconds.
    time_budget_s: int = 3000
    # Terminal-outcome cache (see ResultCache). Empty = no cache.
    state_path: str = ""
    # The model LiteLLM must report having served. Anything else (a fallback
    # leg) is treated as the model being unavailable.
    expected_model: str = "qwen3.6-35b-a3b"
    # Exit non-zero (CronJobLastRunFailed) once this many runs in a row stopped
    # because the model was unavailable or a fallback answered.
    max_deferred_runs: int = 3

    @staticmethod
    def from_env() -> "Config":
        def req(name: str) -> str:
            val = os.environ.get(name, "").strip()
            if not val:
                sys.exit("missing required env %s" % name)
            return val

        return Config(
            paperless_url=req("PAPERLESS_URL").rstrip("/"),
            paperless_token=req("PAPERLESS_TOKEN"),
            paperless_public_url=os.environ.get("PAPERLESS_PUBLIC_URL", "").rstrip("/"),
            llm_url=req("LLM_URL").rstrip("/"),
            llm_model=os.environ.get("LLM_MODEL", "strong"),
            llm_timeout=int(os.environ.get("LLM_TIMEOUT", "600")),
            notify_url=os.environ.get("NOTIFY_URL", "http://notify-mcp.mcp-system:8060/send"),
            notify_agent=os.environ.get("NOTIFY_AGENT", "ledger"),
            # Default TRUE: a misconfigured job must never write records.
            dry_run=_flag("DRY_RUN", True),
            lookback_days=int(os.environ.get("LOOKBACK_DAYS", "30")),
            report_new_hours=int(os.environ.get("REPORT_NEW_HOURS", "26")),
            max_docs_per_run=int(os.environ.get("MAX_DOCS_PER_RUN", "10")),
            max_imports_per_run=int(os.environ.get("MAX_IMPORTS_PER_RUN", "3")),
            max_ocr_chars=int(os.environ.get("MAX_OCR_CHARS", "60000")),
            time_budget_s=int(os.environ.get("TIME_BUDGET_S", "3000")),
            state_path=os.environ.get("STATE_PATH", ""),
            expected_model=os.environ.get("LLM_EXPECTED_MODEL", "qwen3.6-35b-a3b"),
            max_deferred_runs=int(os.environ.get("MAX_DEFERRED_RUNS", "3")),
        )


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------

class HttpError(Exception):
    def __init__(self, method: str, url: str, status: int | None, msg: str = ""):
        # Never include a response body: it can carry document content.
        path = urllib.parse.urlsplit(url).path
        super().__init__("%s %s -> %s %s" % (method, path, status, msg))
        self.status = status


def http_json(method: str, url: str, *, headers: dict | None = None, body=None,
              form: dict | None = None, timeout: int = 60, with_headers: bool = False):
    """Decoded JSON body, or (body, lower-cased response headers) with_headers."""
    hdrs = {"Accept": "application/json"}
    hdrs.update(headers or {})
    data = None
    if form is not None:
        data = urllib.parse.urlencode(form).encode()
        hdrs["Content-Type"] = "application/x-www-form-urlencoded"
    elif body is not None:
        data = json.dumps(body).encode()
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            data = json.loads(raw) if raw else None
            if with_headers:
                return data, {k.lower(): v for k, v in resp.headers.items()}
            return data
    except urllib.error.HTTPError as e:
        raise HttpError(method, url, e.code) from None
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise HttpError(method, url, None, type(e).__name__) from None


# ---------------------------------------------------------------------------
# Verify-gate helpers (generic, deterministic, independent of the extraction)
# ---------------------------------------------------------------------------

def norm_ws(s: str) -> str:
    """Collapse whitespace runs (incl. non-breaking spaces). Nothing else.

    Characters are NEVER normalized: a garbled sign or dash must make the
    verbatim check fail and reject the document, not get "fixed" into a value.
    """
    return re.sub(r"\s+", " ", s or "").strip()


def ocr_lines(ocr: str) -> list[str]:
    return [ln for ln in (norm_ws(x) for x in (ocr or "").splitlines()) if ln]


def in_doc(ocr: str, needle: str) -> bool:
    """Whitespace-normalized verbatim containment anywhere in the document."""
    n = norm_ws(needle)
    return bool(n) and n in norm_ws(ocr)


def has_number_token(line: str, needle: str) -> bool:
    """`needle` appears verbatim in `line` as a whole token.

    "5" must not match inside "150" or "5.2"; "<1" must not match "<10". The
    token must start the line or follow whitespace or "(" ":" "|", so "2.1"
    never matches a printed "-2.1", "~2.1" or "−2.1": a dropped or garbled
    sign rejects the row instead of flipping the value.
    """
    n = norm_ws(needle)
    if not n:
        return False
    pat = r"(?:^|(?<=[\s(:|]))" + re.escape(n) + r"(?![0-9]|[.,][0-9])"
    return re.search(pat, line) is not None


def has_word_token(line: str, needle: str) -> bool:
    """`needle` appears verbatim as a standalone token (e.g. a flag "H")."""
    n = norm_ws(needle)
    if not n:
        return False
    pat = r"(?<![A-Za-z0-9])" + re.escape(n) + r"(?![A-Za-z0-9])"
    return re.search(pat, line) is not None


_CHECKBOX = re.compile(r"[\u2610-\u2612\u25a1\u25a0\u25cb\u25cf\u25ef\u2713\u2714\u2717\u2718]"
                       r"|\[\s?[xX\u2713\u2714]?\s?\]|\(\s?[xX]?\s?\)")
_YES_NO = re.compile(r"(?<![A-Za-z])yes(?![A-Za-z]).*(?<![A-Za-z])no(?![A-Za-z])"
                     r"|(?<![A-Za-z])no(?![A-Za-z]).*(?<![A-Za-z])yes(?![A-Za-z])", re.I)


def form_markers(ocr: str, *, max_yes_no_lines: int = 2) -> list[str]:
    """Signs the document is a FORM rather than a results table.

    A form's OCR text lists every option, ticked or not, so "the value is
    printed in the document" proves nothing there. Ticks are never interpreted
    from OCR: any checkbox glyph, bracket box, or a run of yes/no option lines
    means a human imports it.
    """
    found = []
    if _CHECKBOX.search(ocr or ""):
        found.append("checkbox glyphs or boxes")
    if sum(1 for ln in ocr_lines(ocr) if _YES_NO.search(ln)) > max_yes_no_lines:
        found.append("run of yes/no option lines")
    return found


# Results-table grammar. A lab report prints one row per test, in columns:
#   <test name> <value> [flag] [previous result columns] <units> <range> [site]
# The column order comes from the table's own header line. A value is accepted
# only when it is the FIRST token after the test name, the flag only from an
# allowlist and only right after the value, and units/range only as the row's
# last whole tokens. Anything else on the row rejects the result.

_NUM_TOKEN = re.compile(r"^[<>]?=?\d+(?:[.,]\d+)*$")      # 95, <1, 1,250, 5.2
_FOOTNOTE = re.compile(r"^0\d$")                           # Labcorp footnote/site code
_DATE_TOKEN = re.compile(r"^\d{1,2}/\d{1,2}/\d{2,4}$")
_SIGN_TOKENS = frozenset(("-", "−", "–", "—", "~", "+", "±"))
_RANGE_END = re.compile(r"(?:\d[\d.,]*\s?-\s?\d[\d.,]*|[<>]=?\s?\d[\d.,]*)(?:\s0\d)?$")
_BARE_WORDS = re.compile(r"^[A-Za-z][A-Za-z ,.'()/-]*$")
_BARE_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9 ,.'()/-]*$")   # "Vitamin B12": digits allowed
_RANGE_TOKEN = re.compile(r"^\d[\d.,]*[-‐-–]\d[\d.,]*$")   # 70-99 as one token
# Footnote or performing-site code printed after the range ("01", "EN"). "IU"
# is a unit, and a flag token is never read as a site code.
_SITE_CODE = re.compile(r"^(?:0\d|(?!IU$)[A-Z]{2}[A-Z0-9]?)$")
# Qualitative result words. "not"/"non" only ever lead a two-word value.
# Urinalysis colour and clarity rows ("Color Yellow Yellow", "Appearance
# Clear Clear") are descriptive results too.
_DESCRIPTIVE_WORDS = ("yellow", "amber", "straw", "colorless", "clear", "cloudy", "hazy",
                      "turbid")
# Urinalysis amount words ("Protein Trace Negative", "Bacteria Few None").
_AMOUNT_WORDS = ("trace", "small", "moderate", "large", "few", "rare", "many", "occasional",
                 "present", "absent")
_QUAL_WORDS = frozenset(("positive", "negative", "reactive", "nonreactive", "non-reactive",
                         "detected", "equivocal", "indeterminate", "borderline", "not", "non")
                        + _DESCRIPTIVE_WORDS + _AMOUNT_WORDS)
# A value printed with its flag glued on ("6.1*"): read as value then "*".
_STARRED = re.compile(r"^([<>]?=?\d+(?:[.,]\d+)*)\*$")
# "Not Estab." printed in the reference-range column.
_NOT_ESTAB = "Not Estab."
# A "name" made only of interpretation words is an interpretation line under a
# result ("Desirable <200 mg/dL", "Very High >=240"), never a test.
_INTERP_WORDS = frozenset((
    "desirable", "optimal", "near", "above", "below", "borderline", "high", "very", "low",
    "normal", "ideal", "acceptable", "deficient", "deficiency", "insufficient",
    "insufficiency", "sufficient", "toxic", "toxicity", "risk", "average", "moderate",
    "elevated"))
# A "name" made only of header words (and interpretation words) with a
# qualitative value is a header fragment ("Result Negative"). With a numeric
# value it is still a row ("Result 5 mg/dL 0-10"), so a dropped one is caught.
_HEADER_WORDS = frozenset((
    "result", "results", "value", "test", "tests", "reference", "range", "interval", "flag",
    "units", "comment", "comments", "status", "final", "note"))
# A page footer ending in a phone number: "800-555-0100", "(800) 555-0100",
# or "Phone 800 555-0100". Never a result row.
_PHONE_END = re.compile(
    r"(?:\b\d{3}[-.]\d{3}[-.]\d{4}|\(\d{3}\)\s?\d{3}[-.]\d{4}"
    r"|\b(?:phone|tel|telephone|fax|call|ph)\b.*\b\d{3}[-.\s]\d{4})\s*$", re.I)
_UNIT_WORDS = frozenset(("fl", "pg", "sec", "seconds", "mm", "mmhg", "iu", "units", "ratio"))
_NUM_RE = r"\d+(?:[.,]\d+)*"
# A whole printed reference range: "70-99", "65 - 99", "-2.0-2.0", "<1.0", ">=60",
# "> OR = 60", one qualitative reference word, or qualitative words joined by
# "/" ("Negative/Trace"). Nothing else is a range.
_QUAL_RANGE_WORD = ("(?:negative|positive|non[- ]?reactive|reactive|not detected|none detected"
                    "|normal|" + "|".join(_DESCRIPTIVE_WORDS + _AMOUNT_WORDS) + ")")
_RANGE_GRAMMAR = re.compile(
    rf"[-−]?{_NUM_RE}\s?[-‐-–]\s?[-−]?{_NUM_RE}"
    rf"|(?:[<>≤≥]=?|[<>]\s?or\s?=)\s?{_NUM_RE}"
    r"|not estab\.?"
    r"|" + _QUAL_RANGE_WORD + r"(?:\s?/\s?" + _QUAL_RANGE_WORD + r")*",
    re.IGNORECASE)


@dataclasses.dataclass(frozen=True)
class TableHeader:
    units_first: bool   # units column printed before the reference range
    previous: bool      # a "previous result" column sits between flag and units


def parse_header(line: str) -> TableHeader | None:
    """A results-table header: names a Result column plus units/range/flag."""
    low = line.casefold()
    val = re.search(r"\bresults?\b", low)
    units = re.search(r"\bunits?\b", low)
    rng = re.search(r"\b(?:reference|range|interval)\b", low)
    flag = re.search(r"\bflags?\b", low)
    if not val or not (units or rng or flag) or re.search(r"\d", low):
        return None
    return TableHeader(units_first=not (units and rng and rng.start() < units.start()),
                       previous=re.search(r"\b(?:previous|prior)\b", low) is not None)


def is_flag_token(tok: str) -> bool:
    return tok.casefold() in _FLAG_STATUS


def row_tokens(text: str) -> list[str]:
    """Whitespace tokens of a row, with a flag glued to the value split off
    ("6.1*" -> "6.1", "*")."""
    out = []
    for t in text.split():
        m = _STARRED.match(t)
        out += [m.group(1), "*"] if m else [t]
    return out


def _merge_not_estab(toks: list[str]) -> list[str]:
    """One token for a "Not Estab." reference column."""
    out, k = [], 0
    while k < len(toks):
        if (toks[k].casefold() == "not" and k + 1 < len(toks)
                and toks[k + 1].casefold() in ("estab.", "estab")):
            out.append(_NOT_ESTAB)
            k += 2
            continue
        out.append(toks[k])
        k += 1
    return out


def split_glued_flag(value: str | None, flag: str | None) -> tuple[str | None, str | None]:
    """A value printed with its flag glued on ("6.1*") as value "6.1" + flag
    "*". Anything else, including a glued star with a different flag, is
    returned unchanged (and then fails the row match)."""
    m = _STARRED.match(norm_ws(value)) if value else None
    if m and flag in (None, "", "*"):
        return m.group(1), "*"
    return value, flag


def _not_estab_at(toks: list[str], k: int) -> bool:
    return (k + 1 < len(toks) and toks[k].casefold() == "not"
            and toks[k + 1].casefold() in ("estab.", "estab"))


def match_result(tokens: list[str], r: dict, hdr: TableHeader) -> str | None:
    """match_row, tolerant of two model answers that carry the printed row
    exactly: a glued flag left on the value ("6.1*" with flag null or "*"),
    and a null ref_range on a row whose range column reads "Not Estab.". The
    row must still show the star right after the value, and "Not Estab." in
    the range column, so a changed digit or a moved column still rejects."""
    value, flag = split_glued_flag(r.get("value"), r.get("flag"))
    r = dict(r, value=value, flag=flag)
    miss = match_row(tokens, r, hdr)
    if miss is not None and not norm_ws(r.get("ref_range")):
        for k in range(len(tokens)):
            if _not_estab_at(tokens, k) and match_row(
                    tokens, dict(r, ref_range=tokens[k] + " " + tokens[k + 1]), hdr) is None:
                return None
    return miss


def match_row(tokens: list[str], r: dict, hdr: TableHeader) -> str | None:
    """None when `tokens` (the row after the test name) are exactly
    value [flag] [previous-result columns] [units] [range] [site code]."""
    val = norm_ws(r.get("value")).split()
    flag = norm_ws(r.get("flag"))
    units = norm_ws(r.get("units")).split()
    rng = norm_ws(r.get("ref_range")).split()
    t = list(tokens)
    if len(t) > 1 and _FOOTNOTE.match(t[0]) and _is_value(t[1]):
        t = t[1:]                       # "Glucose 01 95 ...", "Color 01 Yellow ..." footnote
    if t and t[0] in _SIGN_TOKENS:
        return "sign-like character before the value"
    if not val or t[:len(val)] != val:
        return "value is not the first token after the test name"
    t = t[len(val):]
    if t and is_flag_token(t[0]):
        if not flag:
            return "printed flag was not extracted"
        if t[0] != flag:
            return "flag differs from the printed flag"
        t = t[1:]
    elif flag:
        return "flag not printed right after the value"
    if hdr.previous and t and _FOOTNOTE.match(t[-1]):
        t = t[:-1]                      # trailing performing-site code
    suffix = units + rng if hdr.units_first else rng + units
    cut = len(t) - len(suffix)
    if ((cut < 0 or t[cut:] != suffix) and t and _SITE_CODE.match(t[-1])
            and not is_flag_token(t[-1])):
        t = t[:-1]                      # trailing performing-site code ("EN")
        cut = len(t) - len(suffix)
    if cut < 0 or t[cut:] != suffix:
        return "units/range are not the row's last columns"
    middle = t[:cut]
    if middle and not (hdr.previous and all(
            _NUM_TOKEN.match(x) or is_flag_token(x) or _DATE_TOKEN.match(x) for x in middle)):
        return "unexplained tokens on the row"
    return None


def _after_name(line: str, name: str) -> str | None:
    """The rest of `line` when it STARTS with `name` (case-insensitive, word boundary)."""
    if len(line) < len(name) or line[:len(name)].casefold() != name.casefold():
        return None
    rest = line[len(name):]
    return None if rest[:1].isalnum() else rest


def _bare_number(line: str) -> bool:
    return _NUM_TOKEN.match(line) is not None


def _column_wise(lines: list[str], i: int, headers: dict) -> bool:
    """Name line i is bare and its neighbours look like a column dump:
    a bare name line above it (_bare_name_line), or a bare number two
    lines below it."""
    after = lines[i + 2] if i + 2 < len(lines) else ""
    return ((i > 0 and (i - 1) not in headers and _bare_name_line(lines[i - 1]))
            or _bare_number(after))


def _bare_name_line(line: str) -> bool:
    """`line` is only a test name, perhaps with a trailing footnote code
    ("Folate 01"). A denylist, so any name characters count ("Vitamin B12",
    "Neutrophils %", "Iron & TIBC", "Lymphs [%]"): the line starts with a
    letter, has no ":", and holds no value, range, date or units token
    ("mg/dL"). Word and digit names ("BUN/Creatinine Ratio") always count."""
    name = re.sub(r"\s+0\d\s*$", "", line).strip()
    toks = row_tokens(name)
    if _BARE_WORDS.match(name) is not None or (
            _BARE_NAME.match(name) is not None and not any(_is_value(t) for t in toks)):
        return True
    return (name[:1].isalpha() and ":" not in name and bool(toks)
            and not any(_is_value(t) or _RANGE_TOKEN.match(t) or _DATE_TOKEN.match(t)
                        or (_units_like(t) and re.search(r"[A-Za-z]", t)) for t in toks))


def _under_name_list(lines: list[str], k: int, headers: dict) -> bool:
    """Line k sits in a block of value lines that directly follows a bare
    name line: the value half of a column dump, or a wrapped row's second
    line."""
    j = k - 1
    while j >= 0 and (t := row_tokens(lines[j])) and _is_value(t[0]):
        j -= 1
    return j >= 0 and j not in headers and _bare_name_line(lines[j])


def name_problem(name: str, all_units: set[str]) -> str | None:
    if not re.search(r"[A-Za-z]", name):
        return "test name has no letters"
    if " " not in name and "/" in name:
        return "test name looks like a units string"
    if name.casefold() in all_units:
        return "test name equals an extracted units string"
    return None


def locate_result(lines: list[str], headers: dict, r: dict,
                  names: tuple[str, ...]) -> tuple[list[int], str]:
    """OCR line indices of the row that carries result `r`, or ([], reason).

    The row is the line STARTING with the test name, or that line plus the next
    one when OCR wrapped it: the name line holds nothing else (or a footnote
    code) and the next line is exactly value [flag] [units] [range], starting
    with the value (a number or a qualitative word). Lines that a longer extracted test name also starts are
    skipped ("HDL Cholesterol" never matches "Non HDL Cholesterol").
    """
    name = norm_ws(r.get("test_name"))
    longer = [n for n in names if len(n) > len(name)
              and n.casefold().startswith(name.casefold())]
    why = "test name not found at the start of an OCR row"
    for i, ln in enumerate(lines):
        rest = _after_name(ln, name)
        if rest is None or any(_after_name(ln, n) is not None for n in longer):
            continue
        hdr = next((headers[j] for j in range(i - 1, -1, -1) if j in headers), None)
        if hdr is None:
            why = "no results-table header above the row"
            continue
        toks = row_tokens(rest)
        miss = match_result(toks, r, hdr)
        if miss is None:
            return [i], ""
        why = miss
        bare = not toks or (len(toks) == 1 and _FOOTNOTE.match(toks[0]))
        if bare and i + 1 < len(lines):
            nxt = row_tokens(lines[i + 1])
            if not nxt or not _is_value(nxt[0]):
                continue
            if _column_wise(lines, i, headers):
                why = "column-wise OCR: values are not on the test's row"
                continue
            miss = match_result(toks + nxt, r, hdr)
            if miss is None:
                return [i, i + 1], ""
            why = miss
    return [], why


def _value_then_range(line: str) -> int | None:
    """Index of the value token when `line` holds a value followed by more
    columns that end in a printed range; otherwise None.

    Not a value: a number that is only the range itself ("Optimal: 70 - 99",
    "Desirable: <200"), or numbers that are all ranges (an age table, also
    when spaced: "20 - 29 Years 10 - 20"). A line with three or more plain
    words after the value is prose (a page footer).
    """
    end = _RANGE_END.search(line)
    if not end:
        return None
    head = row_tokens(line[:end.start()])
    first = next((k for k, t in enumerate(head) if _NUM_TOKEN.match(t)), None)
    toks = row_tokens(line)
    if first is None or sum(1 for t in toks[first + 1:] if t.isalpha()) >= 3:
        return None
    after = toks[first + 1:first + 3]
    if len(after) == 2 and after[0] in ("-", "‐", "–", "−") and _NUM_TOKEN.match(after[1]):
        return None  # the "number" opens a spaced range
    return first


def _is_value(tok: str) -> bool:
    return _NUM_TOKEN.match(tok) is not None or tok.casefold() in _QUAL_WORDS


def _units_like(tok: str) -> bool:
    return (re.search(r"[A-Za-z%]", tok) is not None
            and (re.search(r"[/%^*]", tok) is not None or tok.casefold() in _UNIT_WORDS))


def _column_token(tok: str) -> bool:
    """A token that can fill a column after the value: flag, previous result,
    date, units, range (or a piece of one), site code, qualitative word."""
    return bool(_NUM_TOKEN.match(tok) or _RANGE_TOKEN.match(tok) or tok in _SIGN_TOKENS
                or tok == _NOT_ESTAB
                or is_flag_token(tok) or _DATE_TOKEN.match(tok) or _SITE_CODE.match(tok)
                or tok.casefold() in _QUAL_WORDS or _units_like(tok))


def _name_ok(toks: list[str], value: str = "") -> bool:
    """Tokens that can form a test name: no date, no label or time (':'), not
    a reference-interval label (_range_label), and at least one word
    of 2+ letters that is not a flag or qualitative word
    ("25-OH Vitamin D", "WBC" and "eGFR" qualify; "Negative" or "H" alone do not),
    and not only interpretation or header words ("Desirable", "Result")."""
    return (bool(toks) and not any(_DATE_TOKEN.match(t) or ":" in t for t in toks)
            and not _range_label(toks) and not _label_only(toks, value)
            and any(len(re.findall(r"[A-Za-z]", t)) >= 2 and not is_flag_token(t)
                    and t.casefold() not in _QUAL_WORDS for t in toks))


_RANGE_LABEL_WORDS = frozenset(("ref", "reference", "interval", "intervals", "range", "ranges"))


def _range_label(toks: list[str]) -> bool:
    """`toks` label a reference-interval line: two or more numeric ranges
    ("Ref. Interval 100-199 0-149") or a Ref/Reference/Interval word. One
    range-shaped token is part of a test name ("CA 19-9", "CA 15-3")."""
    return (sum(1 for t in toks if _RANGE_TOKEN.match(t)) >= 2
            or any(t.strip(".,:()").casefold() in _RANGE_LABEL_WORDS for t in toks))


def _label_only(toks: list[str], value: str = "") -> bool:
    """`toks` are only interpretation words, or only interpretation and header
    words before a value that is not a number (see _INTERP_WORDS)."""
    words = [w for w in (t.strip(".,()").casefold() for t in toks) if w]
    if all(w in _INTERP_WORDS for w in words):
        return True
    return (not _NUM_TOKEN.match(value)
            and all(w in _INTERP_WORDS or w in _HEADER_WORDS for w in words))


def _row_value_index(toks: list[str]) -> int | None:
    """Index of the value when `toks` read as a test name then a value. A
    qualitative word followed by a word that is not a column belongs to the
    name ("Absolute Large Unstained Cells 0.1 x10E3/uL")."""
    v = next((k for k in range(1, len(toks)) if _is_value(toks[k])
              and (_NUM_TOKEN.match(toks[k]) or k + 1 >= len(toks)
                   or _column_token(toks[k + 1]))), None)
    return v if v is not None and _name_ok(toks[:v], toks[v]) else None


def _qual_groups(toks: list[str]) -> int:
    """Qualitative words in `toks`, counting "Non Reactive"/"Not Detected" once."""
    n, k = 0, 0
    while k < len(toks):
        if toks[k].casefold() in _QUAL_WORDS:
            n += 1
            if toks[k].casefold() in ("non", "not") and k + 1 < len(toks):
                k += 1
        k += 1
    return n


def _is_result_row(line: str, hdr: TableHeader | None = None) -> bool:
    """`line` reads as one result row the way match_row parses one: a test
    name, a value, then ONLY column tokens. A numeric value needs at least one
    column after it (a bare "name number" line is indistinguishable from a
    header field such as an account number); a qualitative value ("Reactive")
    does not. Extra numbers or dates after the value count only as a
    previous-result column: under a header that has one, and with the
    previous result's date printed (so an interpretation table such as
    "2X Avg.Risk 9.6 7.1" under a lipid result is not a row). At most one
    qualitative reference after the value. A value that is the low end of a
    spaced range ("70 - 99") is not a value. A flag glued
    to the value ("6.1*") and a "Not Estab." range column read as columns,
    and a footnote code before the value ("01") is skipped.
    """
    toks = _merge_not_estab(row_tokens(line))
    v = _row_value_index(toks)
    if v is None:
        return False
    if _FOOTNOTE.match(toks[v]) and v + 1 < len(toks) and _is_value(toks[v + 1]):
        toks = toks[:v] + toks[v + 1:]  # "Color, Urine 01 Yellow Yellow": footnote code
    rest = toks[v + 1:]
    if not all(_column_token(t) for t in rest) or _qual_groups(rest) > 1:
        return False
    if len(rest) > 1 and rest[0] in _SIGN_TOKENS and _NUM_TOKEN.match(rest[1]):
        return False
    extra_num = any(_NUM_TOKEN.match(t) and not _FOOTNOTE.match(t) for t in rest)
    has_date = any(_DATE_TOKEN.match(t) for t in rest)
    if (extra_num or has_date) and not (hdr and hdr.previous and has_date):
        return False
    return bool(rest) or not _NUM_TOKEN.match(toks[v])


def _has_column(toks: list[str]) -> bool:
    return any(t not in _SIGN_TOKENS for t in toks)


def value_problem(value: str) -> str | None:
    """A value is a number ("95", "-2.1", "<0.5", "1,250", or "6.1*" with its
    flag glued on) or qualitative result words ("Negative", "Non Reactive",
    "Yellow", "Trace"). Anything else ("Pending", "TNP", "QNS", "See Note")
    is not a result and is never imported, nor is a qualitative value cut
    short ("Not" with "Detected" put in the units)."""
    toks = norm_ws(value).split()
    num = toks[0].removeprefix("-") if len(toks) == 1 else ""
    if num and (_NUM_TOKEN.match(num) or _STARRED.match(num)):
        return None
    if toks and toks[-1].casefold() in ("not", "non"):
        return "qualitative value is cut short"  # "Not" of "Not Detected"
    if toks and all(t.casefold() in _QUAL_WORDS for t in toks):
        return None
    return "value is not a number or a qualitative result word"


def field_problem(r: dict) -> str | None:
    """Shape checks on the extracted range and units, independent of the OCR
    match: a range must be one whole range expression and units one unit
    token, so a model that folds columns together ("mg/dL 70-99") or puts a
    number in the units field is rejected even if the row text matches."""
    rr = norm_ws(r.get("ref_range") or "")
    if rr and not _RANGE_GRAMMAR.fullmatch(rr):
        return "reference range is not a single printed range"
    u = norm_ws(r.get("units") or "")
    if u and not _units_field_ok(u):
        return "units are not a single unit token"
    return None


def _units_field_ok(u: str) -> bool:
    """One unit token ("mg/dL", "x10E3/uL"), or a ratio unit plus one
    lower-case qualifier word as printed ("mg/g creat"). A qualitative word
    ("Detected", "Reactive") is never units. The qualifier may not
    be a number, range, flag, qualitative or interpretation word, so a model
    that folds a column into the units ("mg/dL 70-99", "mg/dL high") still
    fails."""
    toks = u.split(" ")
    head = toks[0]
    if (len(toks) > 2 or _NUM_TOKEN.match(head) or _RANGE_TOKEN.match(head)
            or head.casefold() in _QUAL_WORDS or not re.search(r"[A-Za-z%]", head)):
        return False
    if len(toks) == 1:
        return True
    q = toks[1]
    return (re.search(r"[A-Za-z]/[A-Za-z]", head) is not None
            and re.fullmatch(r"[a-z]{3,8}", q) is not None
            and not is_flag_token(q) and q not in _QUAL_WORDS and q not in _INTERP_WORDS
            and q not in _HEADER_WORDS and not _RANGE_GRAMMAR.fullmatch(q))


def two_up_lines(lines: list[str], headers: dict) -> list[int]:
    """Lines under a results header that hold two complete result rows side
    by side ("WBC 5.2 x10E3/uL 3.4-10.8 RBC 4.50 x10E6/uL 4.14-5.80"): a test
    name, value and at least one column, then a second test name, value and at
    least one column. The verify gate reads one result per row, so such a
    document goes to manual import."""
    out, hdr = [], None
    for i, ln in enumerate(lines):
        if i in headers:
            hdr = headers[i]
            continue
        toks = _merge_not_estab(row_tokens(ln))
        v = _row_value_index(toks) if hdr else None
        if v is None:
            continue
        k = v + 1
        # A capitalised short word followed by a value is the next test's
        # name ("RBC 4.50"), not a site code; a flag ("HH") never is.
        while k < len(toks) and _column_token(toks[k]) and not (
                _SITE_CODE.match(toks[k]) and toks[k][:1].isalpha()
                and not is_flag_token(toks[k])
                and k + 1 < len(toks) and _is_value(toks[k + 1])):
            k += 1
        if k == len(toks) or not _has_column(toks[v + 1:k]):
            continue
        second = toks[k:]
        w = _row_value_index(second)
        if w is not None and _has_column(second[w + 1:]) and _is_result_row(" ".join(second), hdr):
            out.append(i)
    return out


def result_row_lines(lines: list[str], headers: dict) -> list[int]:
    """Name lines of the result rows under a results header.

    A row is any line _is_result_row accepts (test name, numeric or
    qualitative value, then only flag / units / range / site columns, plus
    previous-result columns under a header that has them), or a line whose value is followed by columns ending in a
    printed range (_value_then_range). A row that OCR wrapped counts too: a
    bare name line (optionally with a footnote code) followed by a line that
    starts with the value, unless the layout is column-wise. A line that is
    the rest of a row with no name (it starts with the value) counts as well,
    so it must be the second line of a located wrapped row. The completeness
    check needs every one of these lines covered by an extracted result.
    """
    out, hdr = [], None
    for i, ln in enumerate(lines):
        if i in headers:
            hdr = headers[i]
            continue
        if hdr is None:
            continue
        toks = row_tokens(ln)
        if not toks or _PHONE_END.search(ln):
            continue
        if _is_result_row(ln, hdr):
            out.append(i)
            continue
        if (_is_value(toks[0]) and toks[0].casefold() not in _INTERP_WORDS
                and (_is_result_row("Analyte " + ln, hdr)
                     or ((_value_then_range(ln) == 0
                          or (len(toks) == 1 and not _FOOTNOTE.match(toks[0])))
                         and _under_name_list(lines, i, headers)))):
            # The rest of a row with no name, or a bare value under a list
            # of bare names: only the second line of a wrapped row covers
            # it (the value lines of a column dump never are).
            out.append(i)
            continue
        if not toks[0][:1].isalpha():
            continue
        first = _value_then_range(ln)
        if first is not None:
            head = row_tokens(ln)
            # A "name" holding a numeric range is a reference table line
            # ("Ref. Interval 100-199 0-149 >39"), not a test.
            if (first >= 1 and not _label_only(head[:first], head[first])
                    and not _range_label(head[:first])):
                out.append(i)
            continue
        name = toks[:-1] if len(toks) > 1 and _FOOTNOTE.match(toks[-1]) else toks
        if any(_NUM_TOKEN.match(t) for t in name) or i + 1 >= len(lines) or (i + 1) in headers:
            continue
        nxt = row_tokens(lines[i + 1])
        # A bare name line over a word-value line ("Color, Urine 01" /
        # "Yellow Yellow"). The name must read as a test name (no "Label:").
        word_row = (bool(nxt) and nxt[0].casefold() in _QUAL_WORDS and _name_ok(name)
                    and _is_result_row("Analyte " + lines[i + 1], hdr))
        if ((_value_then_range(lines[i + 1]) == 0 or word_row)
                and not _column_wise(lines, i, headers)):
            out.append(i)
    return out


_DATE_FORMATS = (
    "%m/%d/%Y", "%m/%d/%y", "%Y-%m-%d", "%m-%d-%Y", "%m-%d-%y", "%Y/%m/%d",
    "%b %d, %Y", "%B %d, %Y", "%b %d %Y", "%B %d %Y", "%d %b %Y", "%d %B %Y",
    "%d-%b-%Y", "%d-%b-%y", "%m.%d.%Y",
)


def parse_printed_date(s: str | None) -> dt.date | None:
    """Parse a date exactly as printed; a trailing time is ignored. None if unsure."""
    if not s:
        return None
    t = norm_ws(s).replace("Sept", "Sep")
    t = re.split(r"\s+\d{1,2}:\d{2}", t)[0].strip().rstrip(",")
    for fmt in _DATE_FORMATS:
        try:
            return dt.datetime.strptime(t, fmt).date()
        except ValueError:
            continue
    return None


_COLLECT_LABEL = re.compile(r"\b(?:collected|collection|drawn)\b", re.I)
# What may sit between that label and the date: separators and the words
# Date / Time / On ("Date Collected: 03/04/2025", "Collection Date: ...").
_COLLECT_GAP = re.compile(r"(?:[\s:#/-]|date\b|time\b|on\b)*", re.I)


def collection_date_labelled(ocr: str, d: dt.date) -> bool:
    """True when d is printed right after a Collected / Collection / Drawn label
    on the same line. Any other printed date (received, reported, a previous
    result) does not count."""
    renders = date_renderings(d)
    for line in ocr_lines(ocr):
        for m in _COLLECT_LABEL.finditer(line):
            rest = line[_COLLECT_GAP.match(line, m.end()).end():]
            for r in renders:
                if rest.startswith(r) and not rest[len(r):len(r) + 1].isalnum():
                    return True
    return False


def date_renderings(d: dt.date) -> list[str]:
    """The common ways a date is printed, for presence checks (e.g. DOB)."""
    m, dd, y = d.month, d.day, d.year
    return list(dict.fromkeys([
        "%02d/%02d/%04d" % (m, dd, y), "%d/%d/%04d" % (m, dd, y),
        "%02d/%02d/%02d" % (m, dd, y % 100), "%d/%d/%02d" % (m, dd, y % 100),
        d.isoformat(), "%02d-%02d-%04d" % (m, dd, y),
        d.strftime("%b %d, %Y"), d.strftime("%B %d, %Y"),
        "%s %d, %d" % (d.strftime("%b"), dd, y), "%s %d, %d" % (d.strftime("%B"), dd, y),
        d.strftime("%d-%b-%Y"), d.strftime("%d %b %Y"),
    ]))


# A role label owns the text after it, up to the next patient label. That text is
# somebody else's identity (the guarantor, the ordering physician ...), so it never
# counts as the patient's name or DOB.
# The broad role words count anywhere. "Member" and "Client", which also start
# ordinary patient fields ("Member ID", "Client #"), count only as a label: the
# word, then "Name" or a colon ("Member: ...", "Client Name ...").
_ROLE_LABEL = (r"\b(?:guarantor|subscriber|insured|responsible\s+party|policy\s*holder|parent"
               r"|guardian|ordering|physician|provider|referring|doctor|spouse|emergency\s+contact"
               r"|account\s*holder|owner|bill(?:ed)?\s+to|mother|father)\b"
               r"|\b(?:client|member)(?=\s*(?:name\b|:))")
# "PT" is a patient label as "PT Name" / "Pt. Name" in any case, or as "PT:"
# followed by a word other than INR. "PT:INR", "PT: 11.2 sec" and "PT 11.2"
# are the prothrombin time test. patient_gate rewrites such a label to "Patient"
# on the raw line before it casefolds the line.
_PT_LABEL = re.compile(r"\bpt\.?(?=\s*name\b|\s*:\s*(?!inr\b)[a-z])", re.I)
_OWNER = re.compile(r"(?P<role>" + _ROLE_LABEL + r")|(?P<patient>\bpatient\b(?!['’]s))", re.I)
_PATIENT_LABEL = re.compile(r"\b(?:patient|name|dob|d\.o\.b\.?|date of birth|birth\s?date|born)\b", re.I)
_DOB_LABEL = re.compile(r"(?:\bdob|\bd\.o\.b\.?|\bdate of birth|\bbirth\s?date|\bborn)(?!\w)\s*[:#.-]?\s*", re.I)
# A patient-name label. "patient:" counts anywhere on the line; a bare
# "Patient" or "Name" only at the line start, and then only when a LAST, FIRST
# name or a DOB label follows on the line ("Patient Report" is a heading).
_NAME_LABEL = re.compile(
    r"(?P<explicit>\bpatient(?:['’]?s)?\s+(?:(?:full|legal)\s+)?name\b|\bname\s+of\s+patient\b)"
    r"|(?P<colon>\bpatient\s*:|^\W*name\s*:)"
    r"|(?P<bare>^\W*(?:patient|name)\b)", re.I)
_LAST_FIRST = re.compile(r"^\W*[a-z][a-z'’-]+\s*,\s*[a-z][a-z'’-]+", re.I)
_VALUE_END = re.compile(r"(?:\bdob|\bd\.o\.b|\bdate of birth|\bbirth\s?date|\bborn|\bsex\b|\bgender\b"
                        r"|\bage\b|\bmrn\b|\bid\b|\baccount\b|\bphone\b|\baddress\b"
                        r"|\b[a-z]+\s*#)", re.I)  # "Control #": the next column header
# A line made only of label words: a tabular header whose values are on the next line.
_LABEL_ONLY = re.compile(
    r"^(?:[\s:#|/().,-]|\b(?:patient['’]?s?|name|first|last|middle|full|legal|of|dob|d\.o\.b|date"
    r"|birth|birthdate|born|sex|gender|age|id|mrn|details|information|info)\b)*$", re.I)
_PRINTED_DATE = re.compile(
    r"(?<![\w/.-])(?:\d{1,2}[/.-]\d{1,2}[/.-]\d{2,4}|\d{4}[/-]\d{1,2}[/-]\d{1,2}"
    r"|[a-z]{3,9}\.? \d{1,2},? \d{4}|\d{1,2}[ -][a-z]{3,9}[ -]\d{2,4})(?![\w/-]|\.\d)", re.I)
_DOB_REACH = 20
_HONORIFICS = frozenset(("mr", "mrs", "ms", "miss", "mx", "dr"))


def _date_token(text: str, rendering: str) -> bool:
    """`rendering` appears as a whole date token: "1/2/80" never matches "11/2/80"."""
    pat = r"(?<![\w/.-])" + re.escape(rendering.casefold()) + r"(?![\w/-]|\.\d)"
    return re.search(pat, text) is not None


def _patient_text(line: str) -> str:
    """`line` with every role-owned span (guarantor, subscriber ...) blanked out."""
    out, keep, pos = [], True, 0
    for m in _OWNER.finditer(line):
        if keep:
            out.append(line[pos:m.start()])
        keep, pos = m.group("patient") is not None, m.start()
    if keep:
        out.append(line[pos:])
    return " ".join(out).strip()


def patient_gate(ocr: str, name: str, dob: str) -> list[str]:
    """The document must name the patient AND carry their date of birth in one
    patient block, and no patient label may name somebody else.

    A patient block is a line with a Patient / Name / DOB label plus the
    patient label lines directly under it (at most 4 lines: a vertical
    "Patient ... / Date of Birth ..." layout), plus the value line under a
    tabular header made only of labels ("Patient Name  DOB"). Text after a
    role label (guarantor, subscriber, insured, responsible party, policy
    holder, parent/guardian, spouse, ordering physician/provider ...; account
    holder, owner, client, member, bill to, mother, father only as "Word:" or
    "Word Name:") is not part of any block, so a document where the patient
    is only the guarantor, account holder or pet owner fails. A patient-name
    label ("Patient:", "Patient Name", "Pt Name", "Pt:" with a capital P, or
    a bare "Patient" / "Name" at a line start
    followed by LAST, FIRST) must name this patient, and the first full date
    within _DOB_REACH characters after a DOB label ("DOB/Age: 01/02/1980")
    must be this patient's DOB.
    Fails CLOSED when the patient identity is not configured.
    """
    if not name or not dob:
        return ["patient identity not configured (PATIENT_NAME/PATIENT_DOB)"]
    try:
        d = dt.date.fromisoformat(dob.strip())
    except ValueError:
        return ["PATIENT_DOB is not YYYY-MM-DD"]
    lines = [_patient_text(_PT_LABEL.sub("Patient", ln).casefold()) for ln in ocr_lines(ocr)]
    tokens = [t for t in re.split(r"[\s,]+", name.casefold()) if len(t) >= 2]
    renderings = {r.casefold() for r in date_renderings(d)}
    is_label = [bool(_PATIENT_LABEL.search(ln)) for ln in lines]

    def header(i: int) -> bool:
        """Line i is a tabular header whose values sit on line i+1."""
        return (is_label[i] and i + 1 < len(lines) and not is_label[i + 1]
                and bool(_LABEL_ONLY.match(lines[i])))

    def has_name(text: str) -> bool:
        return bool(tokens) and all(
            re.search(r"(?<![a-z])" + re.escape(t) + r"(?![a-z])", text) for t in tokens)

    def has_dob(text: str) -> bool:
        return any(_date_token(text, r) for r in renderings)

    def is_dob(token: str) -> bool:
        return token.casefold() in renderings or parse_printed_date(token) == d

    def names_patient(value: str) -> bool:
        """The name at the start of `value` is this patient (one middle name allowed)."""
        words = [w for w in re.findall(r"[a-z][a-z'’-]+", value) if w not in _HONORIFICS]
        return not words or (words[0] in tokens
                             and all(t in words[:len(tokens) + 1] for t in tokens))

    blocks = []
    for i in range(len(lines)):
        if not is_label[i]:
            continue
        j = i
        while j + 1 < len(lines) and j - i < 3 and is_label[j + 1]:
            j += 1
        if header(j):
            j += 1
        blocks.append(" ".join(lines[i:j + 1]))

    fails = []
    name_ok = [has_name(b) for b in blocks]
    dob_ok = [has_dob(b) for b in blocks]
    if not any(name_ok):
        fails.append("patient name not found next to a patient label")
    if not any(dob_ok):
        fails.append("patient DOB not found next to a patient label")
    if any(name_ok) and any(dob_ok) and not any(a and b for a, b in zip(name_ok, dob_ok)):
        fails.append("patient name and DOB are not in the same patient block")

    other_person = other_dob = False
    for i, ln in enumerate(lines):
        m = _NAME_LABEL.search(ln)
        if m:
            rest = ln[m.end():]
            end = _VALUE_END.search(rest)
            value = rest[:end.start()] if end else rest
            if m.group("bare") and not (_LAST_FIRST.match(value) or _DOB_LABEL.search(rest)):
                value = ""
            elif not re.search(r"[a-z]", value) and header(i):
                value = lines[i + 1]
            if not names_patient(value):
                other_person = True
        for m in _DOB_LABEL.finditer(ln):
            # The first full date within _DOB_REACH characters ("DOB/Age: 05/06/1990").
            dm = _PRINTED_DATE.search(ln, m.end())
            if dm and dm.start() - m.end() <= _DOB_REACH and not is_dob(dm.group(0)):
                other_dob = True
        if header(i) and _DOB_LABEL.search(ln):
            dates = [x.group(0) for x in _PRINTED_DATE.finditer(lines[i + 1])]
            if dates and not any(is_dob(x) for x in dates):
                other_dob = True
    if other_person:
        fails.append("a patient label names another person")
    if other_dob:
        fails.append("a different date of birth next to a patient DOB label")
    return fails


def parse_number(s: str | None) -> float | None:
    if s is None:
        return None
    t = norm_ws(s).replace(",", "")
    if re.fullmatch(r"[-+]?\d+(\.\d+)?", t):
        return float(t)
    return None


def parse_ref_range(s: str | None) -> tuple[float | None, float | None, str | None]:
    """'70-99' -> (70, 99, None); '<200' -> (None, 200, None); '>39' -> (None, None, '>39').

    A lower-bound-only range is kept as text, mirroring how Medikeep shows them;
    anything unparseable is kept as the printed text.
    """
    if not s:
        return None, None, None
    t = norm_ws(s)
    # Parsing an already-verified printed range: an ASCII or typographic dash is
    # only a separator here (a sign never precedes the bounds this matches).
    m = re.fullmatch(r"([0-9.,]+)\s*[-\u2010-\u2013]\s*([0-9.,]+)", t)
    if m:
        lo, hi = parse_number(m.group(1)), parse_number(m.group(2))
        if lo is not None and hi is not None and lo <= hi:
            return lo, hi, None
    m = re.fullmatch(r"(?:<=?|≤)\s*([0-9.,]+)", t)
    if m and parse_number(m.group(1)) is not None:
        return None, parse_number(m.group(1)), None
    return None, None, t[:50]


# ---------------------------------------------------------------------------
# Local LLM (LiteLLM, OpenAI-compatible). NEVER a remote model.
# ---------------------------------------------------------------------------

class LLMUnavailable(Exception):
    """The local model could not answer. An accepted condition: exit 0."""


def first_json_object(text: str) -> dict:
    """Pull the first balanced JSON object out of a model reply."""
    text = re.sub(r"<think>.*?</think>", "", text or "", flags=re.S)
    text = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.M)
    start = text.find("{")
    while start != -1:
        depth, in_str, esc = 0, False, False
        for i in range(start, len(text)):
            c = text[i]
            if in_str:
                if esc:
                    esc = False
                elif c == "\\":
                    esc = True
                elif c == '"':
                    in_str = False
            elif c == '"':
                in_str = True
            elif c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
                if depth == 0:
                    try:
                        obj = json.loads(text[start:i + 1])
                    except ValueError:
                        break
                    if isinstance(obj, dict):
                        return obj
                    break
        start = text.find("{", start + 1)
    raise ValueError("no JSON object in model reply")


class LLM:
    def __init__(self, url: str, model: str, timeout: int, expected_model: str = ""):
        self.url, self.model, self.timeout = url, model, timeout
        self.expected_model = expected_model

    def chat_json(self, system: str, user: str) -> dict:
        body = {
            "model": self.model,
            "temperature": 0,
            "max_tokens": 16384,
            "messages": [{"role": "system", "content": system},
                         {"role": "user", "content": user}],
        }
        try:
            resp, hdrs = http_json("POST", self.url + "/chat/completions", body=body,
                                   headers={"Authorization": "Bearer sk-noauth-local-vllm"},
                                   timeout=self.timeout, with_headers=True)
        except HttpError as e:
            # No answer at all (network, timeout), overload or a server fault:
            # the model is unavailable, stop the run. Any other 4xx is about
            # THIS request (e.g. the document is over the context window).
            if e.status is None or e.status >= 500 or e.status in (408, 429):
                raise LLMUnavailable(str(e)) from None
            raise Unhandled("rejected", "model request rejected (HTTP %s)" % e.status) from None
        # LiteLLM rewrites the body's "model" to the requested alias ("strong"),
        # so the deployment that actually answered comes from its
        # x-litellm-model-name header (e.g. "openai/qwen3.6-35b-a3b"). Without
        # LiteLLM in front (a direct vLLM URL) the body's "model" is the served
        # model itself.
        served = hdrs.get("x-litellm-model-name") or (
            resp.get("model") if isinstance(resp, dict) else None)
        fell_back = (hdrs.get("x-litellm-attempted-fallbacks") or "0").strip() not in ("", "0")
        if self.expected_model and (fell_back or not (
                isinstance(served, str) and served.rsplit("/", 1)[-1] == self.expected_model)):
            # A fallback leg answered. Never accept a weaker model's extraction.
            raise LLMUnavailable("served by an unexpected model")
        try:
            content = resp["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            raise Unhandled("rejected", "model reply malformed") from None
        try:
            return first_json_object(content)
        except ValueError:
            raise Unhandled("rejected", "model reply not parseable") from None


# ---------------------------------------------------------------------------
# Paperless
# ---------------------------------------------------------------------------

class Paperless:
    FIELDS = "id,document_type,correspondent,tags,added,created"

    def __init__(self, url: str, token: str, public_url: str = ""):
        self.url, self.public_url = url, public_url or url
        self.headers = {"Authorization": "Token " + token, "Accept": "application/json; version=9"}

    def _get(self, path: str):
        return http_json("GET", self.url + path, headers=self.headers, timeout=60)

    def list_added_since(self, since: dt.datetime) -> list[dict]:
        q = urllib.parse.urlencode({"added__gt": since.isoformat(), "ordering": "added",
                                    "page_size": 100, "fields": self.FIELDS})
        out, path = [], "/api/documents/?" + q
        while path:
            page = self._get(path)
            out.extend(page.get("results") or [])
            nxt = page.get("next")
            path = (urllib.parse.urlsplit(nxt)._replace(scheme="", netloc="").geturl()
                    if nxt else None)
        return out

    def get_meta(self, doc_id: int) -> dict:
        return self._get("/api/documents/%d/?fields=%s" % (doc_id, self.FIELDS))

    def get_content(self, doc_id: int) -> str:
        return (self._get("/api/documents/%d/?fields=id,content" % doc_id) or {}).get("content") or ""

    def doc_link(self, doc_id: int) -> str:
        return "%s/documents/%d/details" % (self.public_url, doc_id)


# ---------------------------------------------------------------------------
# Handler interface
# ---------------------------------------------------------------------------

class Unhandled(Exception):
    """The document is in the handler's domain but cannot be auto-imported."""

    def __init__(self, status: str, reason: str):
        super().__init__(reason)
        self.status, self.reason = status, reason


class WriteFailed(Exception):
    """A write or its read-back failed. Real fault: stop writing, exit 1."""


@dataclasses.dataclass
class Outcome:
    doc_id: int
    handler: str
    status: str            # see STATUSES
    reason: str = ""       # short and value-free: safe for logs
    detail: list[str] = dataclasses.field(default_factory=list)  # email only
    # The model produced this outcome (unparseable reply, schema or verify
    # failure): a later run may get a different answer, so it is retried.
    model_originated: bool = False


MODEL_UNAVAILABLE = "model unavailable"

STATUSES = ("imported", "would-import", "duplicate", "already-imported", "rejected",
            "needs-manual", "needs-triage", "out-of-scope", "unowned", "error",
            "deferred")


class Handler:
    """Base class. Subclasses own one backend; keep them free of core concerns."""

    name = "base"

    def configured(self) -> bool:
        return True

    def matches(self, doc: dict) -> bool:
        raise NotImplementedError

    def already_imported(self, doc: dict) -> bool:
        raise NotImplementedError

    def partial_write(self, doc: dict) -> str | None:
        """Why an earlier run left this document half-written, or None."""
        return None

    def precheck(self, doc: dict, ocr: str) -> None:
        """Deterministic gates that need no model. Raise Unhandled to stop."""

    def extract(self, doc: dict, ocr: str, llm: LLM) -> dict:
        raise NotImplementedError

    def verify(self, extraction: dict, ocr: str) -> list[str]:
        raise NotImplementedError

    def write(self, doc: dict, extraction: dict, dry_run: bool) -> Outcome:
        raise NotImplementedError


# ---------------------------------------------------------------------------
# Handler: medical lab reports -> Medikeep lab-results + components
# ---------------------------------------------------------------------------

COMPONENT_CATEGORIES = ("chemistry", "hematology", "lipids", "endocrinology", "hepatology",
                        "immunology", "microbiology", "urinalysis", "toxicology", "other")

LAB_SYSTEM_PROMPT = """You transcribe medical documents into JSON. You never compute,
convert, round, infer or correct anything: every string you output is copied
character-for-character from the document text, or is null when absent.

Return ONE JSON object and nothing else:
{
  "document_kind": "lab_report" | "visit_note" | "imaging_report" | "prescription" |
                   "order" | "non_record" | "other",
  "collection_date": "<specimen collection date exactly as printed, or null>",
  "performing_lab": "<performing laboratory name exactly as printed, or null>",
  "panels": [
    {
      "panel_name": "<panel or order name exactly as printed>",
      "test_code": "<order/test code exactly as printed, or null>",
      "results": [
        {
          "test_name": "<the test name printed at the START of its own result row>",
          "value": "<result exactly as printed, including any < or > sign>",
          "units": "<units exactly as printed on that row, or null>",
          "ref_range": "<reference range exactly as printed on that row, or null>",
          "flag": "<abnormal flag exactly as printed on that row (e.g. H, L), or null>",
          "category": "<one of: %s>"
        }
      ]
    }
  ]
}

document_kind: "lab_report" only for laboratory RESULTS. Use "order" for a lab
order or requisition without results, "non_record" for benefits/plan documents,
formulary letters, invoices or bills, risk-calculator printouts and prep or
patient instructions. For anything that is not "lab_report", return "panels": [].
Include every result row exactly once. Do not include headers, comments or
interpretation text as results, and never output a result whose row has no
printed value. A word result ("Negative", "Non Reactive") is a printed value.
"value" is always the current result, the first value after the name; a
number in a previous-result column (with its date) is never "value".
test_name is the name printed at the start of that result's own row, never a
longer or different name for the same test printed elsewhere on the page. If
the row reads "Ferritin 01 85 ng/mL 30-400" and a heading or comment elsewhere
says "Ferritin, Serum Iron Studies", test_name is "Ferritin".
Footnote or site codes printed after a test name (such as "01" or "02") are
never a flag and never part of the value: leave them out.
Copy word or qualitative reference ranges exactly as printed ("Negative",
"Clear", "Yellow", "Negative/Trace"); they are never null when printed.
Copy units exactly as printed, every character and digit ("mL/min/1.73").
A flag printed glued to the value goes in "flag", not "value": a printed
"6.1*" is "value": "6.1", "flag": "*". A reference range printed as
"Not Estab." is copied into "ref_range" exactly as "Not Estab.".""" % ", ".join(COMPONENT_CATEGORIES)


DOCUMENT_KINDS = ("lab_report", "visit_note", "imaging_report", "prescription", "order",
                  "non_record", "other")


def _s(x) -> str | None:
    """Model string field -> stripped str or None."""
    if x is None:
        return None
    if not isinstance(x, (str, int, float)):
        raise ValueError("expected a string")
    t = norm_ws(str(x))
    return t if t and t.lower() not in ("null", "none", "n/a") else None


def validate_lab_schema(raw: dict) -> dict:
    """Schema-validate and normalize the model output. Raises ValueError."""
    if not isinstance(raw, dict):
        raise ValueError("not an object")
    kind = _s(raw.get("document_kind")) or "other"
    if kind not in DOCUMENT_KINDS:
        kind = "other"          # model text never reaches a reason or log line
    panels_in = raw.get("panels") or []
    if not isinstance(panels_in, list):
        raise ValueError("panels is not a list")
    panels = []
    for p in panels_in:
        if not isinstance(p, dict) or not isinstance(p.get("results") or [], list):
            raise ValueError("bad panel")
        results = []
        for r in p.get("results") or []:
            if not isinstance(r, dict):
                raise ValueError("bad result")
            cat = _s(r.get("category"))
            value, flag = split_glued_flag(_s(r.get("value")), _s(r.get("flag")))
            results.append({
                "test_name": _s(r.get("test_name")),
                "value": value,
                "units": _s(r.get("units")),
                "ref_range": _s(r.get("ref_range")),
                "flag": flag,
                "category": cat.lower() if cat and cat.lower() in COMPONENT_CATEGORIES else None,
            })
        panels.append({"panel_name": _s(p.get("panel_name")),
                       "test_code": _s(p.get("test_code")), "results": results})
    return {"document_kind": kind, "collection_date": _s(raw.get("collection_date")),
            "performing_lab": _s(raw.get("performing_lab")), "panels": panels}


_FLAG_STATUS = {"h": "high", "hi": "high", "high": "high", "l": "low", "lo": "low",
                "low": "low", "a": "abnormal", "abn": "abnormal", "abnormal": "abnormal",
                "hh": "critical", "ll": "critical", "c": "critical", "crit": "critical",
                "critical": "critical", "*": "abnormal"}


def component_status(value: float | None, flag: str | None,
                     lo: float | None, hi: float | None) -> str | None:
    """From the printed flag; else derived from the printed range; else unknown."""
    if flag:
        return _FLAG_STATUS.get(flag.strip().lower())
    if value is None or (lo is None and hi is None):
        return None
    if lo is not None and value < lo:
        return "low"
    if hi is not None and value > hi:
        return "high"
    return "normal"


def verify_lab(extraction: dict, ocr: str, patient_name: str, patient_dob: str,
               today: dt.date | None = None) -> list[str]:
    """Deterministic verify gate. Returns failures; empty means it passed.

    Independent of the extraction parse: it re-reads the raw OCR text and
    checks every string the model returned against it.
    """
    fails = list(patient_gate(ocr, patient_name, patient_dob))
    today = today or dt.date.today()
    lines = ocr_lines(ocr)
    cd = extraction.get("collection_date")
    d = parse_printed_date(cd)
    if not cd or not in_doc(ocr, cd):
        fails.append("collection date not printed in the document")
    elif d is None:
        fails.append("collection date is not a recognizable date")
    elif d > today or d.year < 1990:
        fails.append("collection date out of range")
    elif not collection_date_labelled(ocr, d):
        fails.append("collection date is not printed next to a Collected / Collection / "
                     "Drawn label")
    if extraction.get("performing_lab") and not in_doc(ocr, extraction["performing_lab"]):
        fails.append("performing lab name not printed in the document")
    total = 0
    headers = {i: hd for i, line in enumerate(lines) if (hd := parse_header(line)) is not None}
    results = [r for p in extraction.get("panels") or [] for r in p.get("results") or []]
    all_names = tuple(norm_ws(r.get("test_name")) for r in results if r.get("test_name"))
    all_units = {norm_ws(r["units"]).casefold() for r in results if r.get("units")}
    covered: set[int] = set()
    if not headers:
        fails.append("no results-table header (Result / Units / Reference) in the document")
    for p in extraction.get("panels") or []:
        if not p.get("panel_name") or not in_doc(ocr, p["panel_name"]):
            fails.append("panel name not printed in the document")
        elif len(p["panel_name"]) > 200:
            fails.append("panel name too long")
        if p.get("test_code") and not in_doc(ocr, p["test_code"]):
            fails.append("test code not printed in the document")
        for r in p.get("results") or []:
            total += 1
            name = r.get("test_name")
            if not name or len(name) > 200:
                fails.append("result row without a usable test name")
                continue
            bad = name_problem(norm_ws(name), all_units)
            if bad:
                fails.append("%s: %s" % (name, bad))
                continue
            if not r.get("value"):
                fails.append("%s: no value" % name)
                continue
            bad = value_problem(r["value"])
            if bad:
                fails.append("%s: %s" % (name, bad))
                continue
            bad = field_problem(r)
            if bad:
                fails.append("%s: %s" % (name, bad))
                continue
            if not headers:
                continue
            rows, why = locate_result(lines, headers, r, all_names)
            if not rows:
                fails.append("%s: %s" % (name, why))
                continue
            covered.update(rows)
    for i in two_up_lines(lines, headers):
        fails.append("OCR line %d carries two results; import it manually" % (i + 1))
    for i in result_row_lines(lines, headers):
        if i not in covered:
            fails.append("result row on OCR line %d was not extracted" % (i + 1))
    if total == 0:
        fails.append("no result rows extracted")
    if total > 100:
        fails.append("more than 100 result rows")
    return fails


def build_component(r: dict, order: int) -> dict:
    """Medikeep lab-test-component payload from one VERIFIED result row."""
    value_txt = r["value"]
    num = parse_number(value_txt)
    lo, hi, rtext = parse_ref_range(r.get("ref_range"))
    comp = {
        "test_name": r["test_name"][:200],
        "unit": r.get("units"),
        "ref_range_min": lo,
        "ref_range_max": hi,
        "ref_range_text": rtext,
        "category": r.get("category"),
        "display_order": order,
    }
    if num is not None:
        comp.update(result_type="quantitative", value=num,
                    status=component_status(num, r.get("flag"), lo, hi))
    else:
        # Below/above-detection ("<1") and words go in as the exact printed text,
        # never as a number.
        comp.update(result_type="textual", value=None, textual_value=value_txt[:200],
                    status=component_status(None, r.get("flag"), lo, hi))
    if comp["status"] is None:
        comp.pop("status")
    if not comp.get("unit"):
        comp.pop("unit")
    return comp


def panel_labs_result(components: list[dict]) -> str:
    st = {c.get("status") for c in components}
    if "critical" in st:
        return "critical"
    if st & {"high", "low", "abnormal"}:
        return "abnormal"
    if st == {"normal"}:
        return "normal"
    return "inconclusive" if None in st or not st else "normal"


# Our own provenance note on a record this job wrote (see _source_line).
_OWN_CITE = re.compile(r"Source: Paperless (\d{1,7}) .*\(imported by paperless-intake\)")
# The same note anchored to a line of its own, as _source_line() writes it.
_OWN_NOTE = re.compile(r"^Source: Paperless (\d{1,7}) \S+ \(imported by paperless-intake\)[ \t\r]*$", re.M)
# Days either side of a collection date in which a record this job did NOT
# write may hold the same draw (a hand entry often carries the report date).
# A hard edge: day 8 is outside. Records this job wrote must match exactly.
SAME_DRAW_WINDOW_DAYS = 7
_CANCELLED = ("cancelled", "canceled")
_COMPARATOR_VALUE = re.compile(r"(<=|>=|<|>)\s*(-?\d+(?:\.\d+)?)")
# A result the lab has not finalized: a human decides what to import. The
# status word counts only where a report status is printed: alone at a line
# start ("PRELIMINARY", "CORRECTED 03/05/2025"), as a right-aligned stamp at a
# line end, before "report"/"result", after "status" ("Specimen Status:
# Incomplete"), in "has been / was / were corrected", or "previously
# reported", or "report/result is/are corrected/amended". A result that reads
# "Pending" in a column (after a 2+ space gap) counts too, and so does a row
# under a results header that is a test name then "Pending" (see
# _pending_row); prose such as "results pending", "claim is pending" or "this
# test is corrected for albumin" does not. Test names that contain the word (CALCIUM,
# CORRECTED / CORRECTED CALCIUM / PARTIAL PRESSURE OF CO2 / PARTIAL
# THROMBOPLASTIN TIME) never count.
_STATUS_WORD = r"(?:PRELIMINARY|CORRECTED|AMENDED|PARTIAL|INCOMPLETE|PENDING)"
_REPORT_STATUS = re.compile(
    r"(?m)^[^\w\n]*" + _STATUS_WORD + r"\b(?![ \t]*[A-Za-z(])"
    r"|(?<=[^\s,])[ \t]{2,}" + _STATUS_WORD + r"[ \t]*$"
    r"|(?i:\b(?:preliminary|corrected|amended|partial|incomplete)[ \t]+(?:report|results?)\b)"
    r"|(?i:\bstatus[ \t]*[:-]?[ \t]*"
    r"(?:preliminary|corrected|amended|partial|incomplete|pending|in[ \t]+progress)\b)"
    r"|(?i:\b(?:has|have)[ \t]+been[ \t]+(?:corrected|amended)\b)"
    r"|(?i:\b(?:was|were)[ \t]+(?:corrected|amended)\b)"
    r"|(?i:\b(?:report|results?)[ \t]+(?:is|are)[ \t]+(?:corrected|amended)\b)"
    r"|(?i:\bpreviously[ \t]+reported\b)"
    r"|(?i:(?<=\S)[ \t]{2,}pending\b)")

# Words that make a "... pending" line prose rather than a result row.
_PROSE_WORDS = frozenset(("is", "are", "was", "were", "be", "been", "being", "still", "remain",
                          "remains", "result", "results", "test", "tests", "report", "claim"))


def _pending_row(lines: list[str], headers: dict) -> bool:
    """A line under a results header that is a test name then "Pending"
    ("Hemoglobin A1c Pending"): a result not yet reported."""
    under = False
    for i, ln in enumerate(lines):
        if i in headers:
            under = True
            continue
        toks = row_tokens(ln)
        if len(toks) > 2 and _FOOTNOTE.match(toks[-1]):
            toks = toks[:-1]                # "Hemoglobin A1c Pending 01"
        if (under and len(toks) > 1 and toks[-1].casefold().strip(".") == "pending"
                and _name_ok(toks[:-1], toks[-1])
                and not any(t.casefold().strip(".,;") in _PROSE_WORDS for t in toks[:-1])):
            return True
    return False


def report_unfinalized(ocr: str) -> bool:
    """The report is preliminary, corrected, amended or partial, or a result
    on it is still pending."""
    if _REPORT_STATUS.search(ocr):
        return True
    lines = ocr_lines(ocr)
    return _pending_row(lines, {i: hd for i, ln in enumerate(lines)
                                if (hd := parse_header(ln)) is not None})

_CITE = re.compile(r"paperless(?:://document/|\W{0,3}(?:doc(?:ument)?\W{0,3})?(?:id\W{0,3})?#?\s*)(\d{1,7})\b",
                   re.I)


class MedikeepLabHandler(Handler):
    name = "medikeep"
    ENTITY_TYPES = {"lab-results": "lab-result", "encounters": "encounter",
                    "procedures": "procedure", "medications": "medication",
                    "immunizations": "immunization", "conditions": "condition",
                    "treatments": "treatment", "symptoms": "symptom", "allergies": "allergy"}

    def __init__(self, env: dict, paperless: Paperless):
        self.url = env.get("MEDIKEEP_URL", "").rstrip("/")
        self.user = env.get("MEDIKEEP_USER", "")
        self.password = env.get("MEDIKEEP_PASS", "")
        self.patient_id = int(env.get("PATIENT_ID", "1"))
        self.patient_name = env.get("PATIENT_NAME", "")
        self.patient_dob = env.get("PATIENT_DOB", "")
        self.doc_types = _ids(env.get("MEDICAL_DOC_TYPE_IDS"))
        self.correspondents = _ids(env.get("MEDICAL_CORRESPONDENT_IDS"))
        # Auto-import only from these (lab) correspondents; every other medical
        # document is reported for manual import. Empty = nothing auto-imports.
        self.lab_correspondents = _ids(env.get("MEDICAL_LAB_CORRESPONDENT_IDS"))
        self.manual_doc_types = _ids(env.get("MEDICAL_MANUAL_DOC_TYPE_IDS"))
        self.complete_ordered = _flag("COMPLETE_ORDERED_PLACEHOLDERS", False, env)
        self.paperless = paperless
        self.headers: dict = {}
        self.linked: set[str] = set()
        self.orphans: dict[str, list] = {}
        self.lab_results: list[dict] = []
        self._inflight: int | None = None
        self._ready = False

    # -- plumbing -----------------------------------------------------------
    def configured(self) -> bool:
        return bool(self.url and self.user and self.password
                    and (self.doc_types or self.correspondents))

    def _api(self, method: str, path: str, body=None):
        return http_json(method, self.url + "/api/v1" + path, headers=self.headers,
                         body=body, timeout=60)

    def _list(self, path: str) -> list:
        res = self._api("GET", path)
        if isinstance(res, dict):
            res = res.get("items") or res.get("data") or res.get("results") or []
        return res or []

    def prepare(self) -> None:
        if self._ready:
            return
        tok = http_json("POST", self.url + "/api/v1/auth/login",
                        form={"username": self.user, "password": self.password})
        self.headers = {"Authorization": "Bearer " + tok["access_token"]}
        self.refresh()
        self._ready = True

    def refresh(self) -> None:
        """Index every Paperless doc id Medikeep already references.

        Loop guard: any entity-file carrying a paperless_document_id (Medikeep
        attachments ARE Paperless docs), plus any record whose text cites one.
        """
        linked: set[str] = set()
        orphans: dict[str, list] = {}
        for lst, etype in self.ENTITY_TYPES.items():
            rows = self._list("/%s/?patient_id=%d&limit=1000" % (lst, self.patient_id))
            if lst == "lab-results":
                self.lab_results = rows
            for row in rows:
                own = set()
                for v in row.values():
                    if isinstance(v, str):
                        linked.update(m.group(1) for m in _CITE.finditer(v))
                        own.update(m.group(1) for m in _OWN_CITE.finditer(v))
                files = {str(f["paperless_document_id"]).strip()
                         for f in self._list("/entity-files/%s/%s/files" % (etype, row["id"]))
                         if f.get("paperless_document_id")}
                linked |= files
                # Our own Source note without the matching file link: a run
                # died between the record POST and the link. Never "done".
                for doc_id in own - files:
                    orphans.setdefault(doc_id, []).append(row["id"])
        self.linked, self.orphans = linked - set(orphans), orphans

    # -- interface ------------------------------------------------------------
    def matches(self, doc: dict) -> bool:
        """Medical type OR medical correspondent. A generic type (e.g. "Order")
        is deliberately NOT a medical type: it only matches via its correspondent."""
        return (doc.get("document_type") in self.doc_types
                or doc.get("correspondent") in self.correspondents)

    def already_imported(self, doc: dict) -> bool:
        self.prepare()
        return str(doc["id"]) in self.linked

    def partial_write(self, doc: dict) -> str | None:
        self.prepare()
        ids = self.orphans.get(str(doc["id"]))
        if not ids:
            return None
        return ("earlier partial write: lab-result %s carries this job's Source note but no "
                "Paperless link; finish or remove it by hand" % ", ".join(str(i) for i in ids))

    def precheck(self, doc: dict, ocr: str) -> None:
        corr = doc.get("correspondent")
        if corr is None or corr not in self.correspondents:
            raise Unhandled("needs-triage", "medical document type from an unknown correspondent")
        if doc.get("document_type") in self.manual_doc_types:
            raise Unhandled("needs-manual", "document type is imported by hand")
        if corr not in self.lab_correspondents:
            raise Unhandled("needs-manual", "not from a lab correspondent; auto-import is labs only")
        markers = form_markers(ocr)
        if markers:
            raise Unhandled("needs-manual", "form layout: " + "; ".join(markers))
        if report_unfinalized(ocr):
            raise Unhandled("needs-manual", "report is preliminary, corrected, amended or partial")
        lines = ocr_lines(ocr)
        headers = {i: hd for i, ln in enumerate(lines) if (hd := parse_header(ln)) is not None}
        two_up = two_up_lines(lines, headers)
        if two_up:   # verify checks one OCR line per result; never sent to the model
            raise Unhandled("needs-manual", "two results side by side on OCR line(s) %s"
                            % ", ".join(str(i + 1) for i in two_up))
        gate = patient_gate(ocr, self.patient_name, self.patient_dob)
        if gate:
            raise Unhandled("rejected", "patient gate: " + "; ".join(gate))

    def extract(self, doc: dict, ocr: str, llm: LLM) -> dict:
        raw = llm.chat_json(LAB_SYSTEM_PROMPT, "Document text:\n\n" + ocr)
        try:
            ex = validate_lab_schema(raw)
        except ValueError as e:
            raise Unhandled("rejected", "model output failed schema: %s" % e) from None
        kind = ex["document_kind"]
        if kind == "non_record":
            raise Unhandled("out-of-scope", "not a medical record")
        if kind != "lab_report":
            raise Unhandled("needs-manual", "%s is not auto-imported yet" % kind)
        return ex

    def verify(self, extraction: dict, ocr: str) -> list[str]:
        return verify_lab(extraction, ocr, self.patient_name, self.patient_dob)

    # -- write ----------------------------------------------------------------
    def plan(self, doc: dict, ex: dict) -> list[dict]:
        """Decide per panel: create | complete-ordered | duplicate | blocked."""
        cdate = parse_printed_date(ex["collection_date"]).isoformat()
        steps = []
        for p in ex["panels"]:
            if not p["results"]:
                continue
            comps = [build_component(r, i + 1) for i, r in enumerate(p["results"])]
            name_key = norm_ws(p["panel_name"]).casefold()
            code = p.get("test_code")
            dup = [x for x in self.lab_results
                   if (x.get("completed_date") or "")[:10] == cdate
                   and ((code and x.get("test_code") == code)
                        or norm_ws(x.get("test_name") or "").casefold() == name_key)]
            ordered = [x for x in self.lab_results if x.get("status") == "ordered"
                       and code and x.get("test_code") == code]
            step = {"panel": p, "components": comps, "cdate": cdate,
                    "labs_result": panel_labs_result(comps)}
            if dup:
                step.update(action="duplicate", target=dup[0]["id"])
            elif ordered and self.complete_ordered:
                step.update(action="complete-ordered", target=ordered[0]["id"])
            elif ordered:
                step.update(action="blocked", target=ordered[0]["id"])
            else:
                step.update(action="create", target=None)
            steps.append(step)
        return steps

    def write(self, doc: dict, ex: dict, dry_run: bool) -> Outcome:
        doc_id = doc["id"]
        steps = self.plan(doc, ex)
        out = Outcome(doc_id, self.name, "would-import" if dry_run else "imported")
        out.detail.append("collection date %s, performing lab %s"
                          % (ex["collection_date"], ex.get("performing_lab") or "n/a"))
        blocked = [s for s in steps if s["action"] == "blocked"]
        if blocked:
            out.status, out.reason = "needs-manual", "ordered placeholder exists"
            out.detail += ["panel %s: ordered placeholder lab-result %s exists; completing it is "
                           "disabled (COMPLETE_ORDERED_PLACEHOLDERS=false)"
                           % (s["panel"]["panel_name"], s["target"]) for s in blocked]
            return out
        todo = [s for s in steps if s["action"] != "duplicate"]
        for s in steps:
            if s["action"] == "duplicate":
                out.detail.append("panel %s: already in Medikeep as lab-result %s (skipped)"
                                  % (s["panel"]["panel_name"], s["target"]))
        differs = [s for s in steps if s["action"] == "duplicate" and self._differs(s)]
        if differs:
            out.status, out.reason = "needs-manual", "duplicate panel differs from the existing record"
            out.detail += ["panel %s: lab-result %s has different components than this document"
                           % (s["panel"]["panel_name"], s["target"]) for s in differs]
            return out
        conflicts = self._same_draw_conflicts(steps, todo) if todo else []
        if conflicts:
            # The panel match above keys on test code or exact panel name. The
            # same results can sit in a record under another name: one entered
            # by hand, or one this job wrote from another copy of the report
            # (a portal download, a re-issue in another layout). Fail closed.
            out.status, out.reason = "needs-manual", "possible earlier import of this report"
            out.detail += conflicts
            return out
        if not todo:
            out.status, out.reason = "duplicate", "every panel already present"
            return out
        for s in todo:
            verb = ("complete ordered lab-result %s" % s["target"]
                    if s["action"] == "complete-ordered" else "create lab-result")
            out.detail.append("panel %s: %s with %d result(s), overall %s"
                              % (s["panel"]["panel_name"], verb, len(s["components"]),
                                 s["labs_result"]))
            for r, c in zip(s["panel"]["results"], s["components"]):
                out.detail.append("  - %s: %s %s (ref %s%s)"
                                  % (r["test_name"], r["value"], r.get("units") or "",
                                     r.get("ref_range") or "n/a",
                                     ", flag " + r["flag"] if r.get("flag") else ""))
        if dry_run:
            return out
        written = []
        self._inflight = None
        try:
            for s in todo:
                written.append(self._write_panel(doc_id, ex, s))
            self._read_back(doc_id, written)
        except (HttpError, KeyError, TypeError, ValueError) as e:
            raise WriteFailed("doc %s: %s (written so far: lab-results %s; in flight: lab-result %s)"
                              % (doc_id, e, [w["id"] for w in written],
                                 self._inflight if self._inflight is not None else "none")) from None
        out.detail.append("lab-results written: %s" % ", ".join(str(w["id"]) for w in written))
        self.linked.add(str(doc_id))
        return out

    @staticmethod
    def _plain_date(raw) -> dt.date | None:
        """completed_date as a date (Medikeep stores a plain, nullable date);
        None when it is empty or not a readable date."""
        try:
            return dt.date.fromisoformat(str(raw or "").strip()[:10])
        except ValueError:
            return None

    def _components(self, x: dict) -> list[dict]:
        return self._list("/lab-test-components/lab-result/%d/components" % x["id"])

    @staticmethod
    def _value_key(c: dict) -> tuple | None:
        """A component's numeric result and unit, without its name: the number,
        or a comparator and number ("<1", "< 1" and ">= 60" alike), plus the
        casefolded unit. None for a result with no unit and for a word result
        ("Negative"): those repeat across unrelated reports."""
        try:
            unit = norm_ws(str(c.get("unit") or "")).casefold()
            if not unit:
                return None
            if c.get("result_type", "quantitative") == "quantitative":
                return None if c.get("value") is None else ("=", float(c["value"]), unit)
            m = _COMPARATOR_VALUE.fullmatch(norm_ws(str(c.get("textual_value") or "")))
            return (m.group(1), float(m.group(2)), unit) if m else None
        except (TypeError, ValueError):
            # A stored value that is not a number ("1,050") is not a value.
            # Never let it raise: the message would carry the result itself.
            return None

    def _written_by_job(self, x: dict) -> bool:
        """This job's Source note on a line of its own AND a Paperless link on
        the record to the doc that note cites. A pasted note is not enough."""
        cited = {m.group(1) for m in _OWN_NOTE.finditer(x.get("notes") or "")}
        if not cited:
            return False
        linked = {str(f["paperless_document_id"]).strip()
                  for f in self._list("/entity-files/lab-result/%s/files" % x["id"])
                  if f.get("paperless_document_id")}
        return bool(cited & linked)

    def _same_draw_conflicts(self, steps: list[dict], todo: list[dict]) -> list[str]:
        """Reasons a lab-result that no panel matched may already hold this
        report. Cancelled records are ignored. "Values" below are distinct
        numeric result + unit pairs (see _value_key).

        * A record this job wrote, dated the collection date (or with an empty
          or unreadable date, which is treated as the collection date),
          conflicts when it holds no components, any of this document's test
          names, or two or more of its values.
        * A record this job wrote for another date within SAME_DRAW_WINDOW_DAYS
          conflicts when most of its values are this document's: the same
          report under a mis-read date. A repeat draw has other values.
        * Any other record counts when its date is within the window, or when
          its date is empty or unreadable and it holds components. An ordered
          placeholder then conflicts on a shared test name or two shared
          values; any other record conflicts whatever it holds (a
          hand-entered import under any name).
        A failed read here stops the run, like any other Medikeep read."""
        cdates = {dt.date.fromisoformat(s["cdate"]) for s in steps}
        matched = {s["target"] for s in steps if s["action"] == "duplicate"}
        rows = [c for s in todo for c in s["components"]]
        names = {norm_ws(c.get("test_name") or "").casefold() for c in rows}
        values = {k for k in map(self._value_key, rows) if k is not None}

        def overlap(comps: list[dict]) -> tuple[set, set, set]:
            keys = {k for k in map(self._value_key, comps) if k is not None}
            return (names & {norm_ws(c.get("test_name") or "").casefold() for c in comps},
                    keys & values, keys)

        out = []
        for x in self.lab_results:
            status = (x.get("status") or "").lower()
            if x["id"] in matched or status in _CANCELLED:
                continue
            d = self._plain_date(x.get("completed_date"))
            if d is not None and not any(abs((d - c).days) <= SAME_DRAW_WINDOW_DAYS
                                         for c in cdates):
                continue
            when = x.get("completed_date") or "empty"
            job = self._written_by_job(x)
            if job:
                comps = self._components(x)
                shared, same, keys = overlap(comps)
                if d is not None and d not in cdates:
                    if keys and len(same) * 2 > len(keys):
                        out.append("lab-result %s (completed date %s) was written by this job for "
                                   "another date but %d of its %d values are this document's; "
                                   "check the collection date" % (x["id"], when, len(same), len(keys)))
                    continue
                if not comps:
                    out.append("lab-result %s (completed date %s) was written by this job but "
                               "holds no components; check it by hand" % (x["id"], when))
                elif shared or len(same) >= 2:
                    out.append("lab-result %s (completed date %s) already holds %d of this "
                               "document's test names and %d of its values"
                               % (x["id"], when, len(shared), len(same)))
                continue
            comps = None
            if d is None:
                comps = self._components(x)
                if not comps:
                    continue    # no date and no results: not evidence of this draw
            if status != "ordered":
                out.append("lab-result %s (completed date %s) was not written by this job and "
                           "no panel matches it by name or code; check for a hand-entered "
                           "import of this report" % (x["id"], when))
                continue
            shared, same, _ = overlap(self._components(x) if comps is None else comps)
            if shared or len(same) >= 2:
                out.append("lab-result %s (completed date %s) is an ordered placeholder that "
                           "already holds %d of this document's test names and %d of its values"
                           % (x["id"], when, len(shared), len(same)))
        return out

    def _differs(self, s: dict) -> bool:
        """True when the existing record's components are not exactly this panel's."""
        def key(c: dict) -> tuple:
            return (norm_ws(c.get("test_name") or "").casefold(),
                    c.get("value") if c.get("result_type", "quantitative") == "quantitative"
                    else norm_ws(c.get("textual_value") or ""),
                    norm_ws(c.get("unit") or "") or None)
        got = self._list("/lab-test-components/lab-result/%d/components" % s["target"])
        return sorted(map(key, got), key=repr) != sorted(map(key, s["components"]), key=repr)

    def _source_line(self, doc_id: int) -> str:
        return "Source: Paperless %d %s (imported by paperless-intake)" % (
            doc_id, self.paperless.doc_link(doc_id))

    def _write_panel(self, doc_id: int, ex: dict, s: dict) -> dict:
        p = s["panel"]
        if s["action"] == "complete-ordered":
            cur = [x for x in self._list("/lab-results/?patient_id=%d&limit=1000" % self.patient_id)
                   if x["id"] == s["target"]][0]
            if cur.get("status") != "ordered":
                raise ValueError("placeholder %s is no longer ordered" % s["target"])
            body = {k: v for k, v in cur.items()
                    if k not in ("id", "created_at", "updated_at", "patient_name",
                                 "practitioner_name", "files")}
            body.update(status="completed", completed_date=s["cdate"],
                        labs_result=s["labs_result"],
                        notes=((cur.get("notes") or "").rstrip() + "\n" + self._source_line(doc_id)).strip())
            # NOTE: this PUT rebuilds the record from the LIST response. Check
            # it against Medikeep's full-record schema (fields the list view
            # omits would be blanked) before COMPLETE_ORDERED_PLACEHOLDERS is
            # ever enabled.
            lr = self._api("PUT", "/lab-results/%d" % s["target"], body)
            lr_id = s["target"]
            self._inflight = lr_id
        else:
            body = {"patient_id": self.patient_id, "test_name": p["panel_name"][:200],
                    "test_code": p.get("test_code"), "facility": ex.get("performing_lab"),
                    "test_category": "blood work", "status": "completed",
                    "completed_date": s["cdate"], "labs_result": s["labs_result"],
                    "notes": self._source_line(doc_id)}
            lr = self._api("POST", "/lab-results/", {k: v for k, v in body.items() if v is not None})
            lr_id = int(lr["id"])
            self._inflight = lr_id      # reported by WriteFailed if a later step fails
        comps = [dict(c, lab_result_id=lr_id) for c in s["components"]]
        self._api("POST", "/lab-test-components/lab-result/%d/components/bulk" % lr_id,
                  {"lab_result_id": lr_id, "components": comps})
        self._api("POST", "/entity-files/lab-result/%d/link-paperless" % lr_id,
                  {"paperless_document_id": str(doc_id)})
        self._inflight = None
        return {"id": lr_id, "step": s}

    def _read_back(self, doc_id: int, written: list[dict]) -> None:
        rows = {x["id"]: x for x in self._list("/lab-results/?patient_id=%d&limit=1000"
                                               % self.patient_id)}
        for w in written:
            s, lr = w["step"], rows.get(w["id"])
            if not lr or lr.get("status") != "completed" or (lr.get("completed_date") or "")[:10] != s["cdate"]:
                raise ValueError("lab-result %s read-back mismatch" % w["id"])
            got = self._list("/lab-test-components/lab-result/%d/components" % w["id"])
            for c in s["components"]:
                match = [g for g in got if g.get("test_name") == c["test_name"]
                         and (g.get("value") == c.get("value") if c["result_type"] == "quantitative"
                              else g.get("textual_value") == c.get("textual_value"))
                         and (g.get("unit") or None) == c.get("unit")]
                if not match:
                    raise ValueError("component read-back mismatch on lab-result %s" % w["id"])
            files = self._list("/entity-files/lab-result/%d/files" % w["id"])
            if not any(str(f.get("paperless_document_id")) == str(doc_id) for f in files):
                raise ValueError("paperless link missing on lab-result %s" % w["id"])
        self._api("GET", "/lab-test-components/patient/%d/all" % self.patient_id)
        self.lab_results = list(rows.values())


# ---------------------------------------------------------------------------
# Scanner core
# ---------------------------------------------------------------------------

def build_handlers(env: dict, paperless: Paperless) -> list[Handler]:
    return [MedikeepLabHandler(env, paperless)]


def is_new(doc: dict, now: dt.datetime, hours: int) -> bool:
    try:
        added = dt.datetime.fromisoformat(doc["added"])
    except (KeyError, TypeError, ValueError):
        return True
    if added.tzinfo is None:
        added = added.replace(tzinfo=dt.timezone.utc)
    return now - added <= dt.timedelta(hours=hours)


PARTIAL_WRITE = "earlier partial write"


# Settings that change what a terminal outcome would be. Only their hash is stored.
_CONFIG_ENV = ("PATIENT_NAME", "PATIENT_DOB", "PATIENT_ID", "MEDICAL_DOC_TYPE_IDS",
               "MEDICAL_CORRESPONDENT_IDS", "MEDICAL_LAB_CORRESPONDENT_IDS",
               "MEDICAL_MANUAL_DOC_TYPE_IDS", "COMPLETE_ORDERED_PLACEHOLDERS")


def config_hash(env: dict, cfg: Config) -> str:
    parts = [env.get(k, "").strip() for k in _CONFIG_ENV] + [cfg.llm_model, cfg.expected_model]
    return hashlib.sha256("\0".join(parts).encode("utf-8")).hexdigest()


def _code_hash() -> str:
    try:
        with open(__file__, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()
    except OSError:
        return "unknown"


class ResultCache:
    """Terminal outcomes from earlier runs, so an unchanged document is not
    re-extracted every day.

    Keyed by Paperless doc id; an entry only applies while the document's OCR
    text, this program's code AND the run configuration (patient identity,
    model, filter ids) are unchanged: one sha256 over all three, so the file
    holds the hash only. Holds status and the short value-free reason, never
    document content. A model-originated rejection (unparseable reply, schema
    or verify-gate failure) or out-of-scope ("non_record") is cached only after
    it repeats on MODEL_RETRIES runs; a model needs-manual (order, other) is
    cached at once, because a person looks at it anyway. Fails open: an unreadable or unwritable
    file just means a fresh extraction. Deleting the file re-evaluates
    everything.

    The "_meta" entry carries run-level counters (consecutive model-deferred
    runs); it is never a doc id.
    """

    TERMINAL = ("rejected", "duplicate", "out-of-scope", "needs-manual")
    MODEL_RETRIES = 3
    RETRIED = ("rejected", "out-of-scope")   # model answers that may differ next run
    META = "_meta"

    def __init__(self, path: str, code_hash: str | None = None, config_hash: str = ""):
        self.path, self.code, self.config = path, code_hash or _code_hash(), config_hash
        self.data: dict = {}
        self.dirty = False
        if not path:
            return
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            self.data = data if isinstance(data, dict) else {}
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as e:
            LOG.warning("result cache unreadable (%s); starting empty", type(e).__name__)

    def digest(self, ocr: str) -> str:
        return hashlib.sha256((self.code + "\0" + self.config + "\0" + ocr)
                              .encode("utf-8", "replace")).hexdigest()

    def get(self, doc_id: int, digest: str) -> dict | None:
        e = self.data.get(str(doc_id))
        return (e if isinstance(e, dict) and e.get("sha256") == digest and "status" in e
                else None)

    def put(self, doc_id: int, digest: str, out: Outcome) -> None:
        if not self.path:
            return
        key = str(doc_id)
        if out.status in self.TERMINAL:
            if out.model_originated and out.status in self.RETRIED:
                prev = self.data.get(key)
                n = (prev.get("attempts", 0) + 1
                     if isinstance(prev, dict) and prev.get("sha256") == digest else 1)
                if n < self.MODEL_RETRIES:
                    self.data[key] = {"sha256": digest, "attempts": n}
                    self.dirty = True
                    return
            self.data[key] = {"sha256": digest, "status": out.status, "reason": out.reason}
            self.dirty = True
        elif key in self.data:
            del self.data[key]
            self.dirty = True

    def note_run(self, model_deferred: bool) -> int:
        """Count consecutive runs stopped by an unavailable model; returns the count."""
        meta = self.data.get(self.META)
        meta = meta if isinstance(meta, dict) else {}
        n = int(meta.get("consecutive_deferred", 0) or 0) + 1 if model_deferred else 0
        if n != meta.get("consecutive_deferred", 0):
            self.data[self.META] = {**meta, "consecutive_deferred": n}
            self.dirty = True
        return n

    def save(self) -> None:
        if not (self.path and self.dirty):
            return
        d = os.path.dirname(self.path) or "."
        try:
            fd, tmp = tempfile.mkstemp(dir=d, prefix=".state-")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self.data, f, sort_keys=True)
            os.replace(tmp, self.path)
            self.dirty = False
        except OSError as e:
            LOG.warning("result cache not saved (%s)", type(e).__name__)


class Scanner:
    def __init__(self, cfg: Config, paperless: Paperless, llm: LLM, handlers: list[Handler],
                 cache: ResultCache | None = None, clock=time.monotonic):
        self.cfg, self.paperless, self.llm = cfg, paperless, llm
        self.cache = cache or ResultCache("")
        self.clock = clock
        self.handlers = [h for h in handlers if h.configured()]
        for h in handlers:
            if not h.configured():
                LOG.warning("handler %s is not configured (filter ids or credentials unset); "
                            "its documents count as unowned", h.name)

    def process(self, doc: dict, *, force: bool = False, state: dict) -> Outcome:
        doc_id = doc["id"]
        if doc.get("document_type") is None:
            # An untyped document may still be one a handler already imported.
            for h in self.handlers:
                if h.already_imported(doc):
                    return Outcome(doc_id, h.name, "already-imported")
            return Outcome(doc_id, "-", "needs-triage", "no document type")
        handler = next((h for h in self.handlers if h.matches(doc)), None)
        if handler is None:
            return Outcome(doc_id, "-", "unowned", "no handler claims it")
        partial = handler.partial_write(doc)
        if partial:
            # Reported on EVERY run (see render_email) until someone finishes or
            # removes the half-written record; never counted as already-imported.
            return Outcome(doc_id, handler.name, "needs-manual", PARTIAL_WRITE, detail=[partial])
        if handler.already_imported(doc) and not (force and self.cfg.dry_run):
            return Outcome(doc_id, handler.name, "already-imported")
        # Dry run writes nothing, so it reports every would-import; the
        # extraction cap below still bounds the model work.
        if not self.cfg.dry_run and state["imports"] >= self.cfg.max_imports_per_run:
            return Outcome(doc_id, handler.name, "deferred", "per-run import cap")
        ocr = self.paperless.get_content(doc_id)
        if not ocr.strip():
            return Outcome(doc_id, handler.name, "needs-manual", "no OCR text")
        if len(ocr) > self.cfg.max_ocr_chars:
            return Outcome(doc_id, handler.name, "needs-manual", "OCR text too long")
        digest = self.cache.digest(ocr)
        hit = None if force else self.cache.get(doc_id, digest)
        if hit:
            return Outcome(doc_id, handler.name, hit["status"],
                           "unchanged since last run (cached): %s" % hit.get("reason", ""))
        out = self._extract_and_write(handler, doc, ocr, state)
        if out.status != "deferred":
            self.cache.put(doc_id, digest, out)
        return out

    def _extract_and_write(self, handler: Handler, doc: dict, ocr: str, state: dict) -> Outcome:
        doc_id = doc["id"]
        try:
            handler.precheck(doc, ocr)
            if state["extractions"] >= self.cfg.max_docs_per_run:
                return Outcome(doc_id, handler.name, "deferred", "per-run extraction cap")
            left = self.cfg.time_budget_s - (self.clock() - state["started"])
            if left < self.cfg.llm_timeout + 60:
                return Outcome(doc_id, handler.name, "deferred", "run time budget")
        except Unhandled as u:
            return Outcome(doc_id, handler.name, u.status, u.reason.split(":")[0],
                           detail=[u.reason])
        try:
            state["extractions"] += 1
            ex = handler.extract(doc, ocr, self.llm)
        except Unhandled as u:
            return Outcome(doc_id, handler.name, u.status, u.reason.split(":")[0],
                           detail=[u.reason], model_originated=True)
        fails = handler.verify(ex, ocr)
        if fails:
            return Outcome(doc_id, handler.name, "rejected",
                           "verify gate: %d failure(s)" % len(fails), detail=fails,
                           model_originated=True)
        out = handler.write(doc, ex, self.cfg.dry_run)
        if out.status in ("imported", "would-import"):
            state["imports"] += 1
        return out

    def run(self, docs: list[dict], *, force: bool = False) -> tuple[list[Outcome], bool]:
        """Returns (outcomes, write_fault)."""
        state = {"extractions": 0, "imports": 0, "started": self.clock()}
        outcomes: list[Outcome] = []
        self.deferred_runs = 0
        try:
            for doc in docs:
                try:
                    out = self.process(doc, force=force, state=state)
                except LLMUnavailable as e:
                    LOG.warning("local model unavailable (%s); stopping this run cleanly", e)
                    outcomes.append(Outcome(
                        doc["id"], "-", "deferred", MODEL_UNAVAILABLE,
                        detail=["a fallback model answered" if "unexpected model" in str(e)
                                else "no answer (unreachable, timeout, overload or 5xx)"]))
                    break
                except WriteFailed as e:
                    LOG.error("write fault, stopping writes: %s", e)
                    outcomes.append(Outcome(doc["id"], "-", "error", "write/read-back failed",
                                            detail=[str(e)]))
                    return outcomes, True
                outcomes.append(out)
                LOG.info("doc %s: %s %s%s", out.doc_id, out.handler, out.status,
                         " (%s)" % out.reason if out.reason else "")
        finally:
            self.deferred_runs = self.cache.note_run(
                any(o.reason == MODEL_UNAVAILABLE for o in outcomes))
            self.cache.save()
        return outcomes, False


def summarize(outcomes: list[Outcome]) -> dict:
    counts = {s: 0 for s in STATUSES}
    for o in outcomes:
        counts[o.status] = counts.get(o.status, 0) + 1
    return {k: v for k, v in counts.items() if v}


def render_email(outcomes: list[Outcome], docs_by_id: dict, cfg: Config,
                 now: dt.datetime, paperless: Paperless, deferred_runs: int = 0) -> str | None:
    """Markdown body, or None when there is nothing new worth a mail. A run
    stopped by an unavailable model (or a fallback answer) always mails."""
    head = {"imported", "would-import", "error"}
    attention = {"rejected", "needs-manual", "needs-triage"}
    # A model "non_record" answer is only reachable past the lab-correspondent
    # precheck, so it is a lab document the model refused: a person checks it.
    show = [o for o in outcomes
            if o.status in head or o.reason == PARTIAL_WRITE
            or ((o.status in attention or (o.status == "out-of-scope" and o.model_originated))
                and is_new(docs_by_id.get(o.doc_id, {}), now, cfg.report_new_hours))]
    model_down = [o for o in outcomes if o.reason == MODEL_UNAVAILABLE]
    if not show and not model_down:
        return None
    lines = ["%s run. Counts: %s" % ("DRY-RUN (nothing written)" if cfg.dry_run else "LIVE",
                                     json.dumps(summarize(outcomes)))]
    if model_down:
        lines.append("Run stopped: local model unavailable (%s). Consecutive runs stopped "
                     "this way: %d; the job fails at %d." % (
                         "; ".join(model_down[0].detail) or "unknown", max(deferred_runs, 1),
                         cfg.max_deferred_runs))
    deferred = [o for o in outcomes if o.status == "deferred"]
    if deferred:
        lines.append("Deferred to a later run: %d (%s)" % (
            len(deferred), ", ".join(sorted({o.reason for o in deferred}))))
    lines.append("")
    order = ["error", "imported", "would-import", "rejected", "needs-manual", "needs-triage"]
    for status in order:
        group = [o for o in show if o.status == status]
        if not group:
            continue
        lines.append("## %s (%d)" % (status, len(group)))
        for o in group:
            lines.append("- Paperless doc %d (%s) %s%s" % (
                o.doc_id, o.handler, paperless.doc_link(o.doc_id),
                ": " + o.reason if o.reason else ""))
            lines.extend("    " + d for d in o.detail)
        lines.append("")
    return "\n".join(lines)


def notify(cfg: Config, subject: str, body: str) -> None:
    """Non-fatal: a failed send is logged; the run result stands on its own."""
    try:
        http_json("POST", cfg.notify_url, timeout=30,
                  body={"subject": subject, "body": body, "agent": cfg.notify_agent})
        LOG.info("summary emailed via notify-mcp")
    except HttpError as e:
        LOG.error("notify-mcp send failed: %s", e)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--force-doc", type=int, help="process only this Paperless doc id")
    ap.add_argument("--dry-run", action="store_true", help="force DRY_RUN on")
    ap.add_argument("--no-email", action="store_true", help="never send the summary email")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    cfg = Config.from_env()
    if args.dry_run:
        cfg = dataclasses.replace(cfg, dry_run=True)
    paperless = Paperless(cfg.paperless_url, cfg.paperless_token, cfg.paperless_public_url)
    llm = LLM(cfg.llm_url, cfg.llm_model, cfg.llm_timeout, cfg.expected_model)
    scanner = Scanner(cfg, paperless, llm, build_handlers(dict(os.environ), paperless),
                      cache=ResultCache(cfg.state_path,
                                        config_hash=config_hash(dict(os.environ), cfg)))
    now = dt.datetime.now(dt.timezone.utc)

    try:
        if args.force_doc:
            docs = [paperless.get_meta(args.force_doc)]
        else:
            docs = paperless.list_added_since(now - dt.timedelta(days=cfg.lookback_days))
        outcomes, fault = scanner.run(docs, force=bool(args.force_doc))
    except HttpError as e:
        LOG.error("backend unreachable or auth failed: %s", e)
        return 1

    summary = summarize(outcomes)
    LOG.info("PAPERLESS_INTAKE_RESULT=%s", json.dumps(
        {"dry_run": cfg.dry_run, "docs_scanned": len(docs), **summary}, sort_keys=True))
    body = render_email(outcomes, {d["id"]: d for d in docs}, cfg, now, paperless,
                        deferred_runs=scanner.deferred_runs)
    if body is None:
        LOG.info("nothing new to report; no email sent")
    elif args.no_email:
        LOG.info("email suppressed (--no-email)")
    else:
        notify(cfg, "paperless-intake: %s" % ", ".join(
            "%d %s" % (v, k) for k, v in summary.items()
            if k in ("imported", "would-import", "rejected", "needs-manual", "error"))
            or ("model unavailable" if any(o.reason == MODEL_UNAVAILABLE for o in outcomes)
                else "report"),
            body)
    return exit_code(fault, scanner.deferred_runs, cfg)


def exit_code(fault: bool, deferred_runs: int, cfg: Config) -> int:
    """1 on a write fault, or once the model has been unavailable for
    MAX_DEFERRED_RUNS runs in a row (so CronJobLastRunFailed fires)."""
    if fault:
        return 1
    if cfg.max_deferred_runs > 0 and deferred_runs >= cfg.max_deferred_runs:
        LOG.error("model unavailable on %d consecutive runs (limit %d); failing the run",
                  deferred_runs, cfg.max_deferred_runs)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
