# Data classification

Every narrative artifact this repo produces — PR descriptions, README
content, mdBook chapters, memory entries, prompts sent to remote
models, summaries, blog drafts — carries an implicit data tier. Pick
the tier before you emit. Per HOMELAB-SPEC Layer 5.

## Tiers

- **Public** — May appear in published docs, summaries, external-facing
  artifacts (repo READMEs, mdBook output rendered at
  <https://rwlove.github.io/home-ops/>, anything Anthropic or other
  external readers see).
- **Internal** — Cluster internals, runbooks, decisions. Vault and repo.
  Not external.
- **Restricted** — Secrets, the media-pull stack and the media-library app, anything Rob has
  flagged restricted. Never summarized, never indexed for retrieval,
  never emitted to remote models.

## Restricted patterns in this repo

- Secrets — any 1Password reference values, key material, API tokens,
  OIDC client secrets, htpasswd content. If it's behind an
  `ExternalSecret`, the resolved value is restricted.
- **Do not name the media-pull stack apps, the download clients, or the media-library app in PR descriptions, READMEs,
  mdBook output, or any artifact a third party could see** (per
  HOMELAB-SPEC Layer 2 #2). They exist in `kubernetes/apps/media/`
  but narrative artifacts treat them as "the media stack."
  - **Applies to issues too**: titles, bodies and comments. An upstream
    link whose own URL names one of these apps can't appear either. Write
    "upstream link tracked privately" and keep the link in a Vikunja todo;
    for a tracking issue use `Watch: none`.
  - **Accepted exception: machine-generated dependency metadata.**
    Renovate PR titles, its Dependency Dashboard, and old bot-authored
    dashboard issues carry image names derived from the public manifests.
    They can't be scrubbed meaningfully (PRs can't be deleted, the
    dashboard regenerates every run), and they reveal nothing the public
    manifests don't. Don't edit or mass-delete them. The rule targets
    narrative we write. Audited 2026-11-21: every human-authored issue,
    title and comment was scrubbed. Old body and comment revisions need
    the owner to delete them in the GitHub UI ("edited" → revision → ⋯ →
    "Delete revision from history"), since the API can't.
- **Media file names are restricted** (per HOMELAB-SPEC Layer 2 #10).
  Track / album / artist filenames and library paths never appear in
  commit messages, PR titles/descriptions, public code, code comments,
  `docs/`, or externally-visible metadata. Describe the *issue*
  generically — "a library track", "the affected file" — never the
  name. This applies even when debugging a specific file (e.g. a bad
  tag on one track): reference it by an opaque ID (gonic track id,
  DB row id) in public artifacts, not its filename. MusicBrainz IDs
  and similar opaque public identifiers are fine; the human-readable
  name is not.
- Anything under `kubernetes/apps/security/` — this namespace exists
  for hardening / audit work; assume restricted unless proven
  otherwise.
- Specific hostnames, internal IPs, MAC addresses unless required for
  the technical content. Prefer roles (`the gateway`, `the storage
  node`) over names in external artifacts.
- **Personal identifiers — the home street address and household member
  names** (HOMELAB-SPEC Layer 2 #1 / Layer 5). These must never appear in
  **any** tracked file in this public repo — not in manifests, agent
  system prompts, docs, comments, or paths (there is no manifest
  exemption, unlike the app-name rule above). Personas hold *method, not
  private facts*: use a generic descriptor (`his home`, `the household
  user`) and fetch the specifics at runtime via tools. Enforced in CI by
  the `data-classification-scrub.yaml` job, which greps every tracked file
  against the `RESTRICTED_PII_REGEX` repo secret — the match patterns live
  in that secret, never in the repo, so this instruction names the
  *category*, never the values.

## When to check

- Before opening a PR — review the title, body, and any new doc
  content.
- Before writing or updating anything in `docs/src/`.
- Before sending content to a remote model (Anthropic API, etc.).
- Before writing memory entries that might be surfaced elsewhere
  (vault, summaries, indexed retrieval).
- Before producing any external artifact (LinkedIn post, blog draft,
  conference abstract).

## How to redact

- Replace specific names with category descriptors ("the media stack"
  not the actual app names).
- Replace internal hostnames with `<hostname>` or the role (`the
  gateway`, `the storage node`).
- Replace media file names with a generic descriptor (`a library
  track`) or an opaque ID (`gonic tr-<id>`) — never the
  artist/album/track filename or library path.
- For secrets: do not redact — refuse to emit at all. If a secret has
  to appear in narrative, you're producing the wrong artifact.

## What this is NOT

- Not a substitute for ExternalSecrets. That's a separate layer — don't
  commit plaintext secrets to Git regardless of tier.
- Not a code-review rule for inline credentials — gitleaks + pre-commit
  hooks catch those, and they apply to every commit regardless of
  classification.
- This is about **narrative artifacts** — descriptions, summaries,
  prose — that humans or LLMs produce *about* the cluster. The cluster
  manifests themselves follow their own (separate) rules.

## CI enforcement

`.github/workflows/data-classification-scrub.yaml` is the merge-time gate
(`tools/lint-data-classification.py`; the weekly audit is only a backstop):

- **The name list is a secret with one source.** The restricted app names
  live in the 1Password item `data-classification`, field
  `restricted_app_names` (`|`- or newline-separated, `#` comments, `re:`
  prefix for a regex), not in this repo; the audit skill and this doc describe
  the category only. pr-mcp and the Windmill audit read that item directly
  through ExternalSecrets. CI reads the `RESTRICTED_APP_NAMES` repo secret and
  fails if it is unset or its entry count differs from the
  `RESTRICTED_APP_NAMES_COUNT` repo variable. Locally the list comes from
  `$DATACLASS_APP_NAMES` or `~/.config/home-ops/data-classification-names`;
  with neither, the local hook warns loudly and skips. To add a restricted
  app: edit the 1Password item, then run `just k8s dataclass-sync` (it scans
  this checkout with the new list first, then sets the secret, the count
  variable and the local file). `just k8s dataclass-sync --check` compares
  every copy's entry count. Never add a name to a file here. (Older git
  history still carries the previous inline list; history is not rewritten.)
- **Tracked files** — every tracked text file, except manifests
  (`kubernetes/**` that is not Markdown) and machine config that names
  images (`.github/renovate/**`, the image allowlist). Discuss an app in a
  manifest comment, not in prose. The match is delimited by any non-alphanumeric,
  so an embedded identifier (`SVC_<APP>_ADDR`) or `<app>-bridge` is a hit,
  and so are the download-protocol words that stand in for the apps.
- **PR title, body and commit messages** — checked from the event payload on
  open, push and **edit**. A squash merge copies the title and the commit
  list into `main`, so a leak here is permanent history. Reword the
  offending commit (or the PR) and push; the job names the artifact and line,
  never the matched text. Renovate PRs are exempt (accepted exception above).
- **Personal identifiers** — `RESTRICTED_PII_REGEX` is scanned against every
  tracked file and the PR text. If the secret is unset the job **fails**
  rather than skipping.

Run locally: `tools/lint-data-classification.py files --show`.
