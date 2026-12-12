# Paperless intake

`paperless-intake` (`kubernetes/apps/collab/paperless-intake/`) is a scheduled
scanner that finds Paperless documents whose content has not been imported into
the backend that owns it yet, and imports what it can prove. It is a
deterministic CronJob in the zero-Anthropic-token lane: a local model does the
extraction and Python code does every check.

It ships **suspended** with **`DRY_RUN=true`**.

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

   A document whose OCR text and `intake.py` are both unchanged since a run that
   ended in a terminal outcome (rejected, duplicate, out-of-scope,
   needs-manual) reuses that outcome without a model call. See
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
- **No fabrication.** `verify` normalizes whitespace only, never characters.
  Every extracted value must sit in its own column of the test's OCR row:
  - The row is the line that names the test. A test name that is the tail of a
    longer printed name (HDL inside NON HDL) does not match.
  - The value is the first number after the name. A leading footnote code
    such as `01` is skipped. A sign or dash between the name and the value
    fails the match, so a dropped minus is never "fixed".
  - A printed flag must sit right after the value and must equal the
    extracted flag. A flag that was extracted but is not printed there fails.
  - Units and reference range must follow, in the order the table header
    prints them. A previous-result column (value and date) and a trailing
    site code are allowed only when the header names a previous result.
  - A row whose values OCR wrapped onto the next line may use that line only
    when the name line is bare (or holds only a footnote code), the next line
    starts with a number, and the layout is not column-wise (a list of names
    followed by a list of values). A preceding line is never used.
  - A test name with no letters, or one that is a units string, fails.
  - **Completeness.** Every numeric result row in a result table must be
    extracted, including a row OCR wrapped onto two lines. A dropped row
    rejects the whole document. Lines that only look numeric are not rows: an
    interpretation line whose only number is the range (`Optimal: 70 - 99`),
    a line of ranges (an age table), and prose such as a page footer.
  - Any failure rejects the whole document.
- **Patient gate.** The patient's name and date of birth must each appear
  within two lines of a Patient / Name / DOB label, and the date must be a
  whole token (`1/2/80` does not match inside `11/2/80`). A Patient or Name
  label that names somebody else rejects the document, so a document that
  names the patient only as guarantor or subscriber does not pass.
- **Unfinalized reports are never imported.** OCR that marks the report
  PRELIMINARY, CORRECTED, AMENDED or PARTIAL is **needs-manual**. (Test names
  such as PARTIAL THROMBOPLASTIN TIME do not count.)
- **Forms are never interpreted.** Checkbox glyphs, `[ ]` / `[x]` boxes, or a
  run of yes/no options mark the document as a form. A form's OCR lists every
  option whether or not it is ticked, so the document is **needs-manual** and
  is never sent to the model.
- **Append-only.** The handler never deletes or overwrites. An existing record
  for the same panel with the same components is a duplicate and is skipped.
  One that differs (a value, or a component added or missing) is
  **needs-manual**.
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
ceph-block, 1Gi) maps a doc id to the sha256 of `intake.py` plus the OCR text,
and to the terminal outcome. It holds doc ids, digests and fixed reason
strings only, never document content. An unchanged document is not sent to the
model again; a changed document or a new release of `intake.py` re-extracts.
Would-import, imported and deferred outcomes are never cached. `--force-doc`
bypasses the cache. A missing or corrupt file starts empty, so losing the PVC
costs one re-extraction per document.

## Outcomes

| Outcome | Meaning |
|---|---|
| `already-imported` | The backend already links this doc id. |
| `would-import` / `imported` | Verified; written, or would be in a dry run. |
| `duplicate` | A matching record already exists, so nothing was written. |
| `needs-manual` | Real content the importer will not automate, such as a form, a non-lab source, a manual-only type, an unfinalized report, a duplicate that differs, or an earlier partial write. |
| `needs-triage` | Paperless metadata is missing (no type, or an unknown correspondent). |
| `rejected` | Extraction failed verification, the patient gate failed, or the model rejected or garbled the request. |
| `out-of-scope` | The model classified it as not a record (for example a plan booklet or a prep sheet). |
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
Every other medical document is needs-manual. The OCR must also pass the
patient gate for the configured name and date of birth (`PATIENT_NAME`,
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
| `REPORT_NEW_HOURS` | `26` | Rejected / needs-manual / needs-triage items are emailed only for documents added within this window, so they are not repeated daily. |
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
