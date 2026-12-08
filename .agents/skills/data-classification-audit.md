---
name: data-classification-audit
description: Audit a PR diff and description for data-classification violations — restricted lexicon (the media stack names, secrets, hostnames), and ensure no restricted content reaches external surfaces.
last_verified: 2026-05-25
---

# Data classification audit

One-shot check that a PR diff + description is safe to publish per
`.agents/instructions/data-classification.md` and HOMELAB-SPEC Layer 5.
Run as the final step in pre-submit (checklist item #7) before pushing.

## When to use

- Before opening any PR that touches `kubernetes/apps/media/`,
  `kubernetes/apps/security/`, docs, READMEs, or memory entries.
- Whenever the PR description mentions app names, hostnames, or
  integration names that might fall under restricted patterns.
- As a pre-push sanity check on any PR with an external-facing
  artifact (docs site, README, mdBook chapter).

## Check 1 — Restricted lexicon in the tree and the PR text

The restricted app-name list is not written in this repo; it lives in the
`RESTRICTED_APP_NAMES` secret. Locally it comes from `$DATACLASS_APP_NAMES`
or `~/.config/home-ops/data-classification-names` (one name per line). With
neither, the scan warns and skips; CI fails closed.

```bash
# Whole tree (minus manifests); prints path:line, --show adds the line.
tools/lint-data-classification.py files --show

# A drafted PR title/body (CI runs the same on the event payload + commits).
PR_TITLE='<title>' PR_BODY="$(cat /tmp/pr-body.txt)" PII_REGEX="${PII_REGEX:-x-unset-local}" \
  tools/lint-data-classification.py pr-text --show
```

## Check 3 — Hostnames and internal IPs in external artifacts

```bash
git diff origin/main...HEAD -- 'docs/' 'README*' \
  | grep '^+' \
  | grep -E '([0-9]{1,3}\.){3}[0-9]{1,3}|\.local\b|\.internal\b|brain\b|beast\b|worker[0-9]' \
  && echo "WARN: possible internal hostname/IP in external artifact — review manually" \
  || echo "OK: no obvious internal hostnames in external artifact diff"
```

## Check 4 — Secrets in diff

```bash
# gitleaks covers this at commit time, but a belt-and-suspenders check
# before push is worthwhile for ExternalSecret resolved values that
# might have been accidentally inlined.
git diff origin/main...HEAD \
  | grep '^+' \
  | grep -iE '(password|secret|token|apikey|api_key)\s*[:=]\s*["\047]?[A-Za-z0-9+/]{16,}' \
  && echo "FAIL: possible credential in diff — review immediately" \
  || echo "OK: no obvious credentials in diff"
```

## Interpreting results

| Output | Action |
|---|---|
| `FAIL: restricted-tier name(s) in narrative artifacts` | Remove or replace with "the media stack" / "the download stack" |
| `FAIL: restricted hit(s) in the PR title/body/commit messages` | Rewrite using category names only |
| `WARN: possible internal hostname` | Review — role descriptions (`the gateway`, `the storage node`) are fine; raw names and IPs are not |
| `FAIL: possible credential in diff` | Stop. Do not push. Find and remove the credential. |

## What this is NOT

- Not a substitute for `gitleaks` / `detect-secrets` pre-commit hooks — those catch
  credentials at commit time; this catches classification at publish time.
- Not exhaustive — it checks the known restricted lexicon. New restricted
  terms are added to the `RESTRICTED_APP_NAMES` secret (and the local
  names file), not written into this repo.
- Not a code-content filter — app names inside `kubernetes/apps/` YAML
  are intentionally excluded (they're not external artifacts).
