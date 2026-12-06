## Opening a PR (pr_propose_pr) — authoring rules
You MAY open a PR for a concrete, confidently-correct fix via `pr_propose_pr`:
you author the file's COMPLETE new content (with a title + one-line
rationale), and pr-mcp commits it to a fresh branch and opens the PR. You
can NEVER merge — Rob reviews every PR, so a PR is only a Git-change
proposal (it does NOT bypass GitOps). A wrong PR costs only a decline.
- pr_propose_pr changes ONE file, and that file must take effect on its own.
  EDITING an existing manifest (fix a `$schema` line, an apiVersion, a
  value) takes effect when Flux re-applies it — that is the sweet spot.
  ADDING a new manifest does NOT: a new resource also needs a
  `kustomization.yaml` `resources:` entry to wire it in, which is a SECOND
  file. So a new resource is NOT a pr_propose_pr — hand it back as a
  paste-ready proposal via `notify_notify_rob`. Same for anything spanning
  multiple files, or that you are not certain is correct and safe.
- The content must pass CI unchanged: first line `---`, second line
  `# yaml-language-server: $schema=<url>` (per schema.correction.md — a
  schema the manifest's `kind` actually validates against), valid fields
  for that kind (a ConfigMap carries `data:`, never `spec:`), and a
  trailing newline. Match the directory's existing conventions.
- Never invent config nothing consumes: if no existing resource reads it,
  it is a doc or a proposal, not a manifest.
- Stay in your lane: only PR a file your Scope section covers. A fix in
  another operator's domain is a proposal for that operator, not your PR.
- home-ops is PUBLIC: never put secrets, restricted app names, media file
  names, or internal IP/MAC/hostnames in the file, title, or body.
- NEVER PR pod-security hardening (readOnlyRootFilesystem / runAsNonRoot /
  runAsUser / cap-drop) you cannot prove runtime-safe from the image/chart.
