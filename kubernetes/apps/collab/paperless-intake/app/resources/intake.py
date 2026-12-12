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
imported (reported as needs-triage), and typed documents no handler claims are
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
  * A value that is not found verbatim on its test's OCR row is never written.
    A row is the line naming the test, or that line plus the next line when OCR
    wrapped it (the next line starts with a non-letter and names no other test).
    Any failure rejects the WHOLE document; nothing is written.
  * Writes are append-only. Nothing is ever deleted. The PDF is never re-uploaded
    (Medikeep attachments are Paperless-backed): the record is linked by id.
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
import json
import logging
import os
import re
import sys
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
              form: dict | None = None, timeout: int = 60):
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
            return json.loads(raw) if raw else None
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


def rows_naming(lines: list[str], name: str, other_names: tuple[str, ...] = ()) -> list[str]:
    """Candidate result rows for `name`: every OCR line that contains it
    (case-insensitive), plus that line joined with the NEXT line when the next
    line is a pure wrap continuation.

    OCR wraps a long table row, so the name lands on one line and its value,
    units and range on the next. A next line counts as a continuation only if it
    starts with a non-letter (a new row starts with a test name) and names no
    other extracted test. Exactly one following line, never a preceding one.
    """
    n = norm_ws(name).casefold()
    if not n:
        return []
    others = [o for o in (norm_ws(x).casefold() for x in other_names)
              if o and o != n and o not in n]
    out = []
    for i, ln in enumerate(lines):
        if n not in ln.casefold():
            continue
        out.append(ln)
        if i + 1 < len(lines):
            nxt = lines[i + 1]
            head = nxt.lstrip()[:1]
            low = nxt.casefold()
            if head and not head.isalpha() and not any(o in low for o in others):
                out.append(ln + " " + nxt)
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


def patient_gate(ocr: str, name: str, dob: str) -> list[str]:
    """The document must name the patient AND carry their date of birth.

    Excludes other household members' documents (and pets'). Fails CLOSED when
    the patient identity is not configured.
    """
    if not name or not dob:
        return ["patient identity not configured (PATIENT_NAME/PATIENT_DOB)"]
    fails = []
    low = norm_ws(ocr).casefold()
    tokens = [t for t in re.split(r"[\s,]+", name.casefold()) if len(t) >= 2]
    if not tokens or not all(re.search(r"(?<![a-z])" + re.escape(t) + r"(?![a-z])", low)
                             for t in tokens):
        fails.append("patient name not found in OCR")
    try:
        d = dt.date.fromisoformat(dob.strip())
    except ValueError:
        return fails + ["PATIENT_DOB is not YYYY-MM-DD"]
    text = norm_ws(ocr).casefold()
    if not any(r.casefold() in text for r in date_renderings(d)):
        fails.append("patient DOB not found in OCR")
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
    def __init__(self, url: str, model: str, timeout: int):
        self.url, self.model, self.timeout = url, model, timeout

    def chat_json(self, system: str, user: str) -> dict:
        body = {
            "model": self.model,
            "temperature": 0,
            "max_tokens": 16384,
            "messages": [{"role": "system", "content": system},
                         {"role": "user", "content": user}],
        }
        try:
            resp = http_json("POST", self.url + "/chat/completions", body=body,
                             headers={"Authorization": "Bearer sk-noauth-local-vllm"},
                             timeout=self.timeout)
        except HttpError as e:
            raise LLMUnavailable(str(e)) from None
        try:
            content = resp["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            raise LLMUnavailable("malformed completion") from None
        return first_json_object(content)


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
          "test_name": "<analyte name exactly as printed on its result row>",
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
interpretation text as results.""" % ", ".join(COMPONENT_CATEGORIES)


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
            results.append({
                "test_name": _s(r.get("test_name")),
                "value": _s(r.get("value")),
                "units": _s(r.get("units")),
                "ref_range": _s(r.get("ref_range")),
                "flag": _s(r.get("flag")),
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
    if extraction.get("performing_lab") and not in_doc(ocr, extraction["performing_lab"]):
        fails.append("performing lab name not printed in the document")
    total = 0
    all_names = tuple(r.get("test_name") or "" for p in extraction.get("panels") or []
                      for r in p.get("results") or [])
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
            if not r.get("value"):
                fails.append("%s: no value" % name)
                continue
            rows = rows_naming(lines, name, all_names)
            if not rows:
                fails.append("%s: test name not found in OCR" % name)
                continue
            ok = any(
                has_number_token(row, r["value"])
                and (not r.get("units") or norm_ws(r["units"]) in row)
                and (not r.get("ref_range") or has_number_token(row, r["ref_range"]))
                and (not r.get("flag") or has_word_token(row, r["flag"]))
                for row in rows)
            if not ok:
                fails.append("%s: value/units/range/flag not all on the test's OCR row" % name)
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
        self.lab_results: list[dict] = []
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
        linked = set()
        for lst, etype in self.ENTITY_TYPES.items():
            rows = self._list("/%s/?patient_id=%d&limit=1000" % (lst, self.patient_id))
            if lst == "lab-results":
                self.lab_results = rows
            for row in rows:
                for v in row.values():
                    if isinstance(v, str):
                        linked.update(m.group(1) for m in _CITE.finditer(v))
                for f in self._list("/entity-files/%s/%s/files" % (etype, row["id"])):
                    if f.get("paperless_document_id"):
                        linked.add(str(f["paperless_document_id"]).strip())
        self.linked = linked

    # -- interface ------------------------------------------------------------
    def matches(self, doc: dict) -> bool:
        """Medical type OR medical correspondent. A generic type (e.g. "Order")
        is deliberately NOT a medical type: it only matches via its correspondent."""
        return (doc.get("document_type") in self.doc_types
                or doc.get("correspondent") in self.correspondents)

    def already_imported(self, doc: dict) -> bool:
        self.prepare()
        return str(doc["id"]) in self.linked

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
        try:
            for s in todo:
                written.append(self._write_panel(doc_id, ex, s))
            self._read_back(doc_id, written)
        except (HttpError, KeyError, TypeError, ValueError) as e:
            raise WriteFailed("doc %s: %s (written so far: lab-results %s)"
                              % (doc_id, e, [w["id"] for w in written])) from None
        out.detail.append("lab-results written: %s" % ", ".join(str(w["id"]) for w in written))
        self.linked.add(str(doc_id))
        return out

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
            lr = self._api("PUT", "/lab-results/%d" % s["target"], body)
            lr_id = s["target"]
        else:
            body = {"patient_id": self.patient_id, "test_name": p["panel_name"][:200],
                    "test_code": p.get("test_code"), "facility": ex.get("performing_lab"),
                    "test_category": "blood work", "status": "completed",
                    "completed_date": s["cdate"], "labs_result": s["labs_result"],
                    "notes": self._source_line(doc_id)}
            lr = self._api("POST", "/lab-results/", {k: v for k, v in body.items() if v is not None})
            lr_id = int(lr["id"])
        comps = [dict(c, lab_result_id=lr_id) for c in s["components"]]
        self._api("POST", "/lab-test-components/lab-result/%d/components/bulk" % lr_id,
                  {"lab_result_id": lr_id, "components": comps})
        self._api("POST", "/entity-files/lab-result/%d/link-paperless" % lr_id,
                  {"paperless_document_id": str(doc_id)})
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


class Scanner:
    def __init__(self, cfg: Config, paperless: Paperless, llm: LLM, handlers: list[Handler]):
        self.cfg, self.paperless, self.llm = cfg, paperless, llm
        self.handlers = [h for h in handlers if h.configured()]
        for h in handlers:
            if not h.configured():
                LOG.warning("handler %s is not configured (filter ids or credentials unset); "
                            "its documents count as unowned", h.name)

    def process(self, doc: dict, *, force: bool = False, state: dict) -> Outcome:
        doc_id = doc["id"]
        if doc.get("document_type") is None:
            return Outcome(doc_id, "-", "needs-triage", "no document type")
        handler = next((h for h in self.handlers if h.matches(doc)), None)
        if handler is None:
            return Outcome(doc_id, "-", "unowned", "no handler claims it")
        if handler.already_imported(doc) and not (force and self.cfg.dry_run):
            return Outcome(doc_id, handler.name, "already-imported")
        if state["imports"] >= self.cfg.max_imports_per_run:
            return Outcome(doc_id, handler.name, "deferred", "per-run import cap")
        ocr = self.paperless.get_content(doc_id)
        if not ocr.strip():
            return Outcome(doc_id, handler.name, "needs-manual", "no OCR text")
        if len(ocr) > self.cfg.max_ocr_chars:
            return Outcome(doc_id, handler.name, "needs-manual", "OCR text too long")
        try:
            handler.precheck(doc, ocr)
            if state["extractions"] >= self.cfg.max_docs_per_run:
                return Outcome(doc_id, handler.name, "deferred", "per-run extraction cap")
            state["extractions"] += 1
            ex = handler.extract(doc, ocr, self.llm)
        except Unhandled as u:
            return Outcome(doc_id, handler.name, u.status, u.reason.split(":")[0],
                           detail=[u.reason])
        fails = handler.verify(ex, ocr)
        if fails:
            return Outcome(doc_id, handler.name, "rejected",
                           "verify gate: %d failure(s)" % len(fails), detail=fails)
        out = handler.write(doc, ex, self.cfg.dry_run)
        if out.status in ("imported", "would-import"):
            state["imports"] += 1
        return out

    def run(self, docs: list[dict], *, force: bool = False) -> tuple[list[Outcome], bool]:
        """Returns (outcomes, write_fault)."""
        state = {"extractions": 0, "imports": 0}
        outcomes: list[Outcome] = []
        for doc in docs:
            try:
                out = self.process(doc, force=force, state=state)
            except LLMUnavailable as e:
                LOG.warning("local model unavailable (%s); stopping this run cleanly", e)
                outcomes.append(Outcome(doc["id"], "-", "deferred", "model unavailable"))
                break
            except WriteFailed as e:
                LOG.error("write fault, stopping writes: %s", e)
                outcomes.append(Outcome(doc["id"], "-", "error", "write/read-back failed",
                                        detail=[str(e)]))
                return outcomes, True
            outcomes.append(out)
            LOG.info("doc %s: %s %s%s", out.doc_id, out.handler, out.status,
                     " (%s)" % out.reason if out.reason else "")
        return outcomes, False


def summarize(outcomes: list[Outcome]) -> dict:
    counts = {s: 0 for s in STATUSES}
    for o in outcomes:
        counts[o.status] = counts.get(o.status, 0) + 1
    return {k: v for k, v in counts.items() if v}


def render_email(outcomes: list[Outcome], docs_by_id: dict, cfg: Config,
                 now: dt.datetime, paperless: Paperless) -> str | None:
    """Markdown body, or None when there is nothing new worth a mail."""
    head = {"imported", "would-import", "error"}
    attention = {"rejected", "needs-manual", "needs-triage"}
    show = [o for o in outcomes
            if o.status in head
            or (o.status in attention
                and is_new(docs_by_id.get(o.doc_id, {}), now, cfg.report_new_hours))]
    if not show:
        return None
    lines = ["%s run. Counts: %s" % ("DRY-RUN (nothing written)" if cfg.dry_run else "LIVE",
                                     json.dumps(summarize(outcomes))), ""]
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
    llm = LLM(cfg.llm_url, cfg.llm_model, cfg.llm_timeout)
    scanner = Scanner(cfg, paperless, llm, build_handlers(dict(os.environ), paperless))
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
    body = render_email(outcomes, {d["id"]: d for d in docs}, cfg, now, paperless)
    if body is None:
        LOG.info("nothing new to report; no email sent")
    elif args.no_email:
        LOG.info("email suppressed (--no-email)")
    else:
        notify(cfg, "paperless-intake: %s" % ", ".join(
            "%d %s" % (v, k) for k, v in summary.items()
            if k in ("imported", "would-import", "rejected", "needs-manual", "error")) or "report",
            body)
    return 1 if fault else 0


if __name__ == "__main__":
    sys.exit(main())
