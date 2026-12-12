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
   - A document with no type is **needs-triage**. It is never imported.
   - A typed document that no handler claims is counted as **unowned**, so the
     gap stays visible.
3. For an owned document, the handler runs these steps:

   | Step | What it does | Can it write? |
   |---|---|---|
   | `already_imported(doc)` | Is this Paperless doc id already linked in the backend? If so, skip it. This is the loop guard. | no |
   | `precheck(doc, ocr)` | Cheap deterministic gates, run before any model call: shape, source, patient, forms. | no |
   | `extract(doc, ocr, llm)` | Asks the local model (litellm `strong` group) for structured JSON. | no |
   | `verify(extraction, ocr)` | Checks every extracted value against the OCR text, verbatim. | no |
   | `write(...)` | Append-only write, then a read-back that must match. | yes, unless dry run |

4. Write one `PAPERLESS_INTAKE_RESULT=` summary line to the log (counts only),
   and email the run report through notify-mcp when there is something new.

## Safety rails

- **Local models only.** Document text goes to in-cluster litellm, never to a
  remote model.
- **No fabrication.** `verify` normalizes whitespace only, never characters. A
  value, unit, reference range, flag or test name that is not printed on the
  test's OCR row is rejected along with the whole document. A row is the line
  that names the test. When OCR wraps a long row, the row is that line plus the
  next line, but only if the next line starts with a non-letter and names no
  other extracted test. A preceding line is never used. Number matching is
  sign-strict: a Unicode minus or a dropped sign in the OCR fails the match
  rather than being "fixed".
- **Forms are never interpreted.** Checkbox glyphs, `[ ]` / `[x]` boxes, or a
  run of yes/no options mark the document as a form. A form's OCR lists every
  option whether or not it is ticked, so the document is **needs-manual** and
  is never sent to the model.
- **Append-only.** The handler never deletes or overwrites. An existing record
  for the same panel is a duplicate and is skipped.
- **Per-run caps.** `MAX_DOCS_PER_RUN` limits model extractions and
  `MAX_IMPORTS_PER_RUN` limits writes. Anything over a cap is deferred to the
  next run, never dropped.
- **Private output.** Logs carry counts and Paperless doc ids only. Extracted
  values appear only in the email, sent through the notify-mcp relay.

## Outcomes

| Outcome | Meaning |
|---|---|
| `already-imported` | The backend already links this doc id. |
| `would-import` / `imported` | Verified; written, or would be in a dry run. |
| `duplicate` | A matching record already exists, so nothing was written. |
| `needs-manual` | Real content the importer will not automate, such as a form, a non-lab source, or a manual-only type. |
| `needs-triage` | Paperless metadata is missing (no type, or an unknown correspondent). |
| `rejected` | Extraction failed verification, or the patient gate failed. |
| `out-of-scope` | The model classified it as not a record (for example a plan booklet or a prep sheet). |
| `deferred` | Over a per-run cap, or the model was unavailable. It is retried next run. |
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
Every other medical document is needs-manual. The OCR must also print the
configured patient name and date of birth (`PATIENT_NAME`, `PATIENT_DOB`, both
from the ExternalSecret).

A verified panel becomes a Medikeep lab-result plus bulk components. The
original document is then linked with `link-paperless`; nothing is uploaded.
The read-back checks the record, its components and the link. A matching
`ordered` placeholder blocks the import (needs-manual) unless
`COMPLETE_ORDERED_PLACEHOLDERS=true`.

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
| `MAX_IMPORTS_PER_RUN` | `3` | Writes per run. |
| `REPORT_NEW_HOURS` | `26` | Rejected / needs-manual / needs-triage items are emailed only for documents added within this window, so they are not repeated daily. |
| `MAX_OCR_CHARS` | `60000` | Larger OCR text is needs-manual. |
| `LLM_URL` / `LLM_MODEL` / `LLM_TIMEOUT` | — / `strong` / `600` | Local model endpoint. |
| `NOTIFY_URL` / `NOTIFY_AGENT` | notify-mcp / `ledger` | Report sink (the CronJob sets `crusher`). |
| `PAPERLESS_PUBLIC_URL` | — | Base for document links in the report. |

Credentials and subject-specific values come from the `paperless-intake`
ExternalSecret: the Paperless API token, the Medikeep login, and the patient
gate values.

## Running it by hand

```sh
# one dry run now (sends the email report if there is something new)
kubectl -n collab create job --from=cronjob/paperless-intake paperless-intake-manual
kubectl -n collab logs -f job/paperless-intake-manual | grep PAPERLESS_INTAKE_RESULT=
```

The script also accepts `--force-doc <id>` (dry run only, which bypasses the
already-imported check), `--dry-run` and `--no-email`.

## Enabling writes

1. Unsuspend the CronJob, keeping `DRY_RUN=true`. Read a few emailed reports.
2. Flip `DRY_RUN` to `"false"` in a separate PR. Keep the per-run caps low at
   first.
