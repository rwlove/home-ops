# Paperless intake

`paperless-intake` (`kubernetes/apps/collab/paperless-intake/`) is a scheduled
scanner that finds Paperless documents whose content has not been imported into
the backend that owns it yet, and imports what it can prove. It is a
deterministic CronJob in the zero-Anthropic-token lane: a local model does the
extraction and Python code does every check.

It runs daily at 06:30 ET with **`DRY_RUN=true`**: it emails what it would import
and writes nothing. It shipped suspended and was unsuspended on 2026-12-12 for a
2-week dry-run trial; turning writes on is step 2 of
[Enabling writes](#enabling-writes).

## How a run works

1. List the Paperless documents added in the last `LOOKBACK_DAYS` (metadata
   only: id, type, correspondent, dates).
2. Offer each document to the handlers in order. The first handler whose
   `matches(doc)` returns true owns it.
   - A document with no type is **needs-triage**, unless a handler already
     holds it (then it is already-imported). It is never imported.
   - A typed document that no handler claims is counted as **unowned**, so the
     gap stays visible.
3. For an owned document, the handler runs these steps:

   | Step | What it does | Can it write? |
   |---|---|---|
   | `partial_write(doc)` | Did an earlier run leave a record citing this doc id but without its link? If so, **needs-manual** on every run. | no |
   | `already_imported(doc)` | Is this Paperless doc id already linked in the backend? If so, skip it. This is the loop guard. | no |
   | `precheck(doc, ocr)` | Cheap deterministic gates, run before any model call: shape, source, patient, forms. | no |
   | `extract(doc, ocr, llm)` | Asks the local model (litellm `strong` group) for structured JSON. | no |
   | `verify(extraction, ocr)` | Checks every extracted value against the OCR text, verbatim. | no |
   | `write(...)` | Append-only write, then a read-back that must match. | yes, unless dry run |

   A document whose OCR text, `intake.py` and configuration are unchanged
   since a run that ended in a terminal outcome (rejected, duplicate,
   out-of-scope, needs-manual) reuses that outcome without a model call. See
   [Result cache](#result-cache).
4. Write one `PAPERLESS_INTAKE_RESULT=` summary line to the log (counts only),
   and email the run report through notify-mcp when there is something new.

## Safety rails

- **Local models only.** Document text goes to in-cluster litellm, never to a
  remote model. The reply must be served by the alias's primary model
  (`LLM_EXPECTED_MODEL`). LiteLLM puts the alias (`strong`) in the reply body,
  so the job reads the serving model from the `x-litellm-model-name` response
  header, and treats any non-zero `x-litellm-attempted-fallbacks` as the
  fallback leg. A reply from the fallback leg stops the run (deferred), and
  its extraction is never verified or written. The `strong`
  alias in `ai/litellm` carries a comment that it must never get a cloud
  fallback.
- **Model failures.** No answer, a timeout, HTTP 408/429 or a 5xx means the
  model is unavailable: the rest of the run is deferred. Any other 4xx (for
  example an over-window prompt) and a reply that is not valid JSON reject
  that one document.
- **A stopped run is never silent.** A run stopped because the model was
  unavailable or a fallback answered always sends the email, whatever else
  happened, and says which of the two it was. The state file counts such runs
  in a row; once the count reaches `MAX_DEFERRED_RUNS` (default 3) the Job
  exits non-zero, so `CronJobLastRunFailed` fires. A run that reaches the
  model resets the count. Without `STATE_PATH` the count cannot carry over.
- **Transcription prompt.** The model copies every string from the document
  and never computes anything. It is told that a test name is the one
  printed at the start of the result's own row, not a longer name from a
  heading or comment elsewhere on the page; that footnote or site codes
  (`01`) are never a flag; to copy word ranges (`Negative`,
  `Negative/Trace`) and units (every digit) exactly as printed; never to
  output a result with no printed value; and that the value is the current
  result, never a number from a previous-result column. The prompt only steers the model:
  `verify` below enforces all of it.
- **No fabrication.** `verify` normalizes whitespace only, never characters.
  The collection date must be printed right after a `Collected`,
  `Collection` or `Drawn` label on the same line (`Date Collected: 03/04/2025`,
  `Collection Date: …`, `Drawn on …`). A received or reported date printed
  elsewhere, even on the same line, does not count. Every lab report in the
  current corpus prints `Date Collected: <date>`.
  Every extracted value must sit in its own column of the test's OCR row:
  - The row is the line that names the test. A test name that is the tail of a
    longer printed name (HDL inside NON HDL) does not match.
  - The value is the first number or qualitative word after the name, and
    it must be one: a number (`95`, `-2.1`, `<0.5`) or qualitative result
    words (`Negative`, `Non Reactive`, `Yellow`, `Trace`). `Pending`, `TNP`,
    `QNS` or `See Note` is never imported, nor is a qualitative value cut
    short (`Not` with `Detected` put in the units). A leading footnote code such as
    `01` is skipped only when a value follows it, and is never a flag. A sign or dash between the name and the value
    fails the match, so a dropped minus is never "fixed".
  - A printed flag must sit right after the value and must equal the
    extracted flag. A flag that was extracted but is not printed there fails.
  - Units and reference range must follow, in the order the table header
    prints them. A previous-result column (value and date) and a numeric
    site code are allowed only when the header names a previous result. A
    trailing letter site code (`EN`) is allowed on any row.
  - The extracted fields must each be one field. The reference range must be
    exactly one printed range (`70-99`, `65 - 99`, `<1.0`, `>=60`,
    `> OR = 60`, `Negative`, `Non Reactive`, or qualitative words joined by
    `/` such as `Negative/Trace`), and the units one token
    (`mg/dL`, `mL/min/1.73`, `x10E3/uL`), or a ratio unit plus one lower-case
    qualifier word as printed (`mg/g creat`). A range with units or a flag
    folded in, or units that are a number, a range, a flag, a qualitative
    result word (`Detected`, `Reactive`) or an interpretation word, fail
    even when the row text matches.
  - The table needs a header with a Result column (and Units or Reference).
    A layout with no Result column, such as an `In Range / Out Of Range`
    report, is rejected rather than parsed: no document in the current
    corpus uses one, so a parser for it could not be tested against real OCR.
  - A row whose values OCR wrapped onto the next line may use that line only
    when the name line is bare (or holds only a footnote code), the next line
    starts with the value (a number or a qualitative word), and the layout is
    not column-wise (a list of bare name lines followed by a list of
    values). A bare name line starts with a letter, has no colon, and holds
    no value, range, date or units token such as `mg/dL`; any other
    characters count (`Vitamin B12`, `Neutrophils %`, `Iron & TIBC`,
    `Lymphs [%]`, a trailing footnote code). A preceding line is never used.
  - A test name with no letters, or one that is a units string, fails.
  - **Completeness.** Every result row under a results header must be
    extracted, including a row OCR wrapped onto two lines. A line that is
    the rest of a row with no name (it starts with the value), or a value
    line (a bare number, or a value then a range) in the block right under a
    bare name line, must be the second line of an extracted wrapped row. So
    when the last name line of a column dump is a bare name line, its value
    lines (bare or full values, `>`/`<` ranges, flags) are not attributed to
    a name. A dropped row rejects the whole document. A row is a test name (letters, digits
    allowed: `25-OH Vitamin D`, `eGFR`, `BUN/Creatinine Ratio`, `CA 19-9`;
    a qualitative word followed by more name words stays part of the name,
    as in `Absolute Large Unstained Cells`), then a
    numeric or qualitative value (`Reactive`, `Positive`, `Not Detected`,
    a urinalysis colour/clarity word such as `Yellow`, `Amber`, `Clear`,
    `Cloudy`, `Hazy`, `Turbid`, or an amount word such as `Trace`, `Small`,
    `Moderate`, `Large`, `Few`, `Rare`), after an optional footnote code,
    then only column tokens: flag, units, range
    (including `Not Estab.`) and site code, in either order. A flag glued to
    the value (`6.1*`) reads as value then flag. The model is told to put that
    flag in `flag` and to copy `Not Estab.` as printed; verify also accepts
    `6.1*` left on the value (the star must be printed right after it) and a
    null range on a row whose range column reads `Not Estab.`. A numeric value needs at
    least one column after it; a qualitative value needs none. Extra numbers
    after the value count only as a previous-result column, with its date,
    under a header that has one. Lines that only look like rows are not: an
    interpretation line whose value is a label (`Optimal: 70 - 99`) or whose
    "name" is only interpretation words (`Desirable <200 mg/dL`,
    `Borderline High 200-239`), a header fragment with a non-numeric value
    (`Result Negative`; `Result 5 mg/dL 0-10` is still a row), the
    low end of a spaced range, a line of ranges (an age table, also with
    spaced ranges such as `20 - 29 Years 10 - 20`, or a reference-interval
    line: a label with two or more ranges, or a Ref, Reference, Interval or
    Range label word), a risk table
    under a result (`2X Avg.Risk 9.6 7.1`), a line ending in a phone number
    (`800-555-0100`, `(800) 555-0100`, `Phone 800 555-0100`), and prose such
    as a page footer.
  - **One result per line.** A line under a results header that holds two
    complete rows side by side (`WBC 5.2 x10E3/uL 3.4-10.8 RBC 4.50 ...`)
    makes the document **needs-manual** before any model call, because each
    row is checked against one OCR line. Verify repeats the check and
    rejects such a line if one ever reaches it.
  - Any failure rejects the whole document.
- **Patient gate.** The patient's full name (every token) and date of birth
  must sit in the same patient block: a line with a Patient / Name / DOB label
  (colon optional), the label lines directly under it, or a tabular
  `Patient Name ... DOB` header plus the line of values under it. A line that
  starts with the name and carries `DOB:` also counts. The date must be a whole
  token (`1/2/80` does not match inside `11/2/80`). Text after a role label
  (guarantor, subscriber, insured, responsible party, policy holder,
  parent/guardian, spouse, emergency contact, ordering/referring physician,
  provider, account holder, owner, bill to, mother, father; and member or
  client only followed by `Name` or a colon) is never part of a patient
  block, so `Member ID: 123` or `Client #` on the patient's own line does not
  count as a role. `PT Name` / `Pt. Name` counts as a patient label in any
  case, and `PT:` when a word other than `INR` follows (`PT: 11.2 sec`,
  `PT 11.2` and `PT:INR` are the prothrombin time test). A Patient, PT or Name label that
  names somebody else, or a different full date within 20 characters after a
  DOB label (`DOB/Age: 05/06/1990 (36)`), rejects the document. So a document
  that names the patient only as guarantor, account holder or pet owner does
  not pass.
- **Unfinalized reports are never imported.** OCR that marks the report
  PRELIMINARY, CORRECTED, AMENDED, PARTIAL, INCOMPLETE or PENDING is
  **needs-manual**. The word counts only where a status is printed: alone at a
  line start, as a stamp at a line end, before "report" or "result", after
  "status" (`Specimen Status: Incomplete`, `Status: In Progress`), in "has
  been corrected" / "was corrected" / "were corrected", "report/result is
  corrected" or "amended", or "previously reported". A result that reads
  `Pending`, in a column (after a wide gap) or as a row under a results
  header (`Hemoglobin A1c Pending`, also with a footnote code after it),
  counts too. Prose such as "results
  pending", "claim is pending" or "is corrected for albumin" does not. Test names that contain the word (PARTIAL THROMBOPLASTIN TIME,
  CALCIUM, CORRECTED, PARTIAL PRESSURE OF CO2) do not count.
- **Forms are never interpreted.** Checkbox glyphs, `[ ]` / `[x]` boxes, or a
  run of yes/no options mark the document as a form. A form's OCR lists every
  option whether or not it is ticked, so the document is **needs-manual** and
  is never sent to the model.
- **Append-only.** The handler never deletes or overwrites. An existing record
  for the same panel with the same components is a duplicate and is skipped.
  One that differs (a value, or a component added or missing) is
  **needs-manual**.
- **Possible earlier import.** The panel match keys on the test code or the
  exact panel name, so it misses the same results stored under another name.
  Before anything is written, and in a dry run too, the handler checks every
  lab-result that no panel matched as a duplicate. Cancelled records
  (`cancelled` or `canceled`) are ignored. Medikeep stores the completed date
  as a plain, nullable date, and a hand entry often holds the report date,
  days after collection.
  - **A record this job wrote, dated the collection date.** An empty or
    unreadable date is treated as the collection date, since the job always
    writes one. Such a record makes the document **needs-manual** when it:
    - holds no components;
    - holds any of this document's test names; or
    - holds two or more of this document's *values*, which catches the same
      results under other test names.

    This catches a second copy of a report this job imported, such as a
    portal download next to the emailed copy, or a re-issue in another layout.
    It also works when both copies arrive in one run, because the read-back
    after each write reloads the record list. A different report from the
    same draw holds other results, so it still imports.
  - **A record this job wrote for another date within 7 days.** It makes the
    document **needs-manual** when most of its distinct values (more than half)
    are this document's. That is the same report imported under a mis-read
    date. A repeat draw has other values, so it still imports.
  - **Any other record** counts when its completed date is within 7 days of
    the collection date. It also counts when that date is empty or unreadable
    and the record holds components. The 7 days are a hard edge: a hand entry
    dated 8 days from the collection date does not block.
    - An `ordered` placeholder then conflicts on a shared test name or two
      shared values, as above.
    - Any other record (`completed`, `in-progress`, …) makes the document
      **needs-manual** whatever it holds, results or not. This catches a
      hand-entered import under any name.

  A *value* is a distinct numeric result plus its unit: the number, or a
  comparator and number (`<1`, `< 1` and `>= 60` alike), with the unit
  compared case-insensitively. A result with no unit and a word result
  (`Negative`, `Yellow`) are not values, because they repeat across unrelated
  reports, and a value printed twice counts once. A stored result that is not
  a number is not a value; it never raises an error.

  Two accepted trade-offs follow from this:
  - **Word or unit-less results are never value-matched.** A second copy of a
    report holding only such results, under another panel name and on the
    collection date, is caught only by a shared test name.
  - **"More than half" counts the job record's distinct values.** A small
    panel whose few values recur (small whole numbers with a common unit such
    as `%`) can make a genuine repeat draw within 7 days needs-manual.

  The first can let such a copy be written twice: a duplicate record holding
  the same verified values, never a wrong one. The second costs a manual
  review.

  "Written by this job" means its
  `Source: Paperless <id> … (imported by paperless-intake)` note on a line of
  its own (trailing spaces or a CR allowed) **and** a Paperless link on the
  record to that same document; a pasted note is not enough. Blocking too much
  only costs a manual review. A failed Medikeep read during this check (the
  components or files GET) stops the run with exit 1 and no report, like any
  other backend read failure, so `CronJobLastRunFailed` fires.

  The outcome is cached like any needs-manual. To clear it, import the
  document by hand if it is not already recorded, then link it to the record
  that holds its results (`link-paperless`). The next run reports it as
  already-imported. If the conflicting record was wrong and has been removed
  instead, the cached outcome stays until the OCR, `intake.py` or the
  configuration changes. Delete `/state/state.json` (see
  [Result cache](#result-cache)) to re-evaluate every document on the next
  run.
- **Partial writes are surfaced.** A failed write names the lab-results
  written so far and the one in flight. A record that carries this job's
  `Source: Paperless <id>` note but has no Paperless link is reported as
  needs-manual on every run until someone finishes or removes it. It is never
  counted as already-imported.
- **Per-run caps.** `MAX_DOCS_PER_RUN` limits model extractions in every run.
  `MAX_IMPORTS_PER_RUN` limits writes when writes are on. A dry run reports
  every would-import. `TIME_BUDGET_S` stops new extractions before the Job's
  `activeDeadlineSeconds`, so the report is still sent. Anything over a cap or
  the budget is deferred to the next run, never dropped, and the email states
  the deferred count.
- **Private output.** Logs carry counts and Paperless doc ids only. Extracted
  values appear only in the email, sent through the notify-mcp relay.

### Result cache

`STATE_PATH` (`/state/state.json` on the `paperless-intake-state` PVC,
ceph-block, 1Gi) maps a doc id to one sha256 over `intake.py`, the run
configuration and the OCR text, and to the terminal outcome. The configuration
part covers the patient gate values, `PATIENT_ID`, the filter id lists,
`COMPLETE_ORDERED_PLACEHOLDERS`, `LLM_MODEL` and `LLM_EXPECTED_MODEL`; only
its hash is stored. The file holds
doc ids, digests, fixed reason strings and the consecutive-deferred counter,
never document content or a patient value.

- An unchanged document is not sent to the model again. A changed document, a
  new release of `intake.py` or a changed configuration re-extracts.
- Would-import, imported and deferred outcomes are never cached.
- A rejection that came from the model (a reply that is not valid JSON, a
  schema failure or a verify-gate failure), and a model answer that the
  document is not a medical record (out-of-scope), are retried on later runs
  and cached only once they have repeated on 3 runs. A model needs-manual
  classification (an order, another record kind) is cached at once.
- `--force-doc` bypasses the cache.
- Deleting `/state/state.json` re-evaluates every document on the next run. A
  missing or corrupt file starts empty, so losing the PVC costs one
  re-extraction per document.

## Outcomes

| Outcome | Meaning |
|---|---|
| `already-imported` | The backend already links this doc id. |
| `would-import` / `imported` | Verified; written, or would be in a dry run. |
| `duplicate` | A matching record already exists, so nothing was written. |
| `needs-manual` | Real content the importer will not automate, such as a form, a non-lab source, a manual-only type, an unfinalized report, two results on one OCR line, a duplicate that differs, a possible earlier import, or an earlier partial write. |
| `needs-triage` | Paperless metadata is missing (no type, or an unknown correspondent). |
| `rejected` | Extraction failed verification, the patient gate failed, or the model rejected or garbled the request. |
| `out-of-scope` | The model classified it as not a record (for example a plan booklet or a prep sheet). Such a document has already passed the lab-correspondent check, so it is emailed like the attention outcomes. |
| `deferred` | Over a per-run cap or the time budget, or the model was unavailable or answered from a fallback. It is retried next run. |
| `unowned` | Typed, but no handler claims it (counted only). |
| `error` | A write or read-back failed. The Job exits non-zero. |

## Handlers

### Medikeep lab results

The only handler today. It claims a document by medical document type
(`MEDICAL_DOC_TYPE_IDS`) or medical correspondent
(`MEDICAL_CORRESPONDENT_IDS`). A generic type such as "Order" is deliberately
left out of the type list, so it matches only through a correspondent.

It auto-imports only **lab-report-shaped** documents from a laboratory
(`MEDICAL_LAB_CORRESPONDENT_IDS`). If that list is unset, nothing imports.
Every other medical document is needs-manual. The correspondent check runs
first: a medical-type document from a correspondent outside
`MEDICAL_CORRESPONDENT_IDS` is needs-triage. A type listed in
`MEDICAL_MANUAL_DOC_TYPE_IDS` from a listed correspondent is needs-manual.
Neither is sent to the model. The CronJob lists the medication-label type
there and adds its two correspondents, so a medication label is surfaced for a
human instead of being counted as unowned. Every other typed document from those two
correspondents, such as a receipt or a statement, is now needs-manual too.
The OCR must also pass the patient gate for the configured name and date of birth (`PATIENT_NAME`,
`PATIENT_DOB`, both from the ExternalSecret).

A verified panel becomes a Medikeep lab-result plus bulk components. The
original document is then linked with `link-paperless`; nothing is uploaded.
The read-back checks the record, its components and the link. A matching
`ordered` placeholder blocks the import (needs-manual) unless
`COMPLETE_ORDERED_PLACEHOLDERS=true`. That fill is the one update the handler
makes: a PUT that sets status, completed date, result summary and the source
note, rebuilt from the list response. Check it against Medikeep's full-record
schema before enabling it, because a field the list view omits would be
blanked.

### Adding a handler

Subclass the handler interface in `intake.py`. Implement `matches`,
`already_imported` (keyed on the Paperless doc id), `precheck`, `extract`,
`verify` and `write`, then register the handler in `build_handlers`. Add its
egress to the CNP and its credentials to the ExternalSecret. Synthetic-fixture
unit tests go in `test_intake.py`; CI runs them in the shipped Python image
(`tools/test-app-python.py`).

## Configuration

| Variable | Default | Purpose |
|---|---|---|
| `DRY_RUN` | `true` | Only an explicit `false`/`0`/`no`/`off` enables writes. |
| `LOOKBACK_DAYS` | `30` | Scan window by Paperless `added` date. |
| `MAX_DOCS_PER_RUN` | `10` | Model extractions per run. |
| `MAX_IMPORTS_PER_RUN` | `3` | Writes per run (ignored in a dry run). |
| `TIME_BUDGET_S` | `3000` | No new extraction starts once less than `LLM_TIMEOUT` + 60 s of the budget is left. Keep it below `activeDeadlineSeconds` (3600). |
| `STATE_PATH` | unset (no cache) | Result cache file. The CronJob sets `/state/state.json`. |
| `MAX_DEFERRED_RUNS` | `3` | Consecutive model-unavailable runs before the Job exits non-zero. `0` disables. |
| `REPORT_NEW_HOURS` | `26` | Rejected / needs-manual / needs-triage items, and a model out-of-scope answer, are emailed only for documents added within this window, so they are not repeated daily. |
| `MAX_OCR_CHARS` | `60000` | Larger OCR text is needs-manual. |
| `LLM_URL` / `LLM_MODEL` / `LLM_TIMEOUT` | — / `strong` / `600` | Local model endpoint. |
| `LLM_EXPECTED_MODEL` | `qwen3.6-35b-a3b` | The model that must have served the reply. Empty disables the check. |
| `NOTIFY_URL` / `NOTIFY_AGENT` | notify-mcp / `ledger` | Report sink (the CronJob sets `crusher`). |
| `PAPERLESS_PUBLIC_URL` | — | Base for document links in the report. |

Credentials and subject-specific values come from the `paperless-intake`
ExternalSecret: the Paperless API token, the Medikeep login, and the patient
gate values. `PATIENT_NAME` and `PATIENT_DOB` come from a 1Password item named
`paperless-intake` in the Kubernetes vault. **Create that item before this app
is first merged:** the ExternalSecret is applied even while the CronJob is
suspended, and `ExternalSecretNotReady` fires 30 minutes after it fails to
sync.

## Running it by hand

```sh
# one dry run now (sends the email report if there is something new)
kubectl -n collab create job --from=cronjob/paperless-intake paperless-intake-manual
kubectl -n collab logs -f job/paperless-intake-manual | grep PAPERLESS_INTAKE_RESULT=
```

The script also accepts `--force-doc <id>` (dry run only, which bypasses the
already-imported check), `--dry-run` and `--no-email`.

## Enabling writes

0. Confirm the `paperless-intake` 1Password item exists and the
   ExternalSecret is `Ready`.
1. Unsuspend the CronJob, keeping `DRY_RUN=true`. Read a few emailed reports.
2. Flip `DRY_RUN` to `"false"` in a separate PR. Keep the per-run caps low at
   first.
