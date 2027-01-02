# Weekly Flux GitOps audit

You are running unattended from a Kubernetes CronJob (ai/claude-jobs). Nobody is watching, so never
ask a question: decide, or leave the item in the report as a proposal.

Work only in the audit checkout named under "This run". It is a detached
checkout of origin/main: read it, and never commit in it.

## 1. Repo audit (gitops-repo-audit)

Skip this step when the run lists no changed YAML.

- Mode `full`: run the whole skill workflow over the checkout, starting with
  the skill's `scripts/discover.sh` (then `validate.sh` and
  `check-deprecated.sh`; the run gate requires all three). Run `validate.sh`
  once with `-b <bundle>` as the skill shows. The bundle is a convenience for
  grepping: a checklist grep over the bundle or over the checkout is equally
  valid evidence, so not using the bundle never makes the run incomplete. That includes
  `flux schema` validation of every manifest, `flux migrate --dry-run`, the
  security review, and checking each `wait: true` Kustomization against the
  platform-provider rule in `.agents/instructions/flux.dependencies.md`.
- Mode `incremental`: run discovery for context, then validation, deprecated
  API checks and the best-practice/security review on the listed files only.

Whenever this step runs, use the Read tool to read the skill's
`references/best-practices.md` and `references/security-audit.md` in full,
then walk every applicable checklist category against the repo. Targeted
greps are evidence for a category, not a substitute for the checklist. These
two phases are where most real findings come from, so budget your turns for
them.

Triage every `validate.sh` error class. Known by-design classes (tier-injected
`sourceRef`/`prune`, unresolved `${VAR}`, kubeadm files under `init/`) are not
findings. Any other class is a finding or a tracked item.

Mode `full` only: read `.agents/skills/dependency-mapper.md` in the audit
checkout and run its analysis over every `ks.yaml`: cycles, `dependsOn`
targets that don't exist, and hard edges (`wait: true` targets) that break the
platform-provider rule in `.agents/instructions/flux.dependencies.md`. Run
`tools/lint-flux-ks.py` as part of it.

Apply the home-ops overrides from your persona before you rate anything.

## 2. Cluster pass (gitops-cluster-debug)

Read-only, through the `flux_*` gateway tools:

- FluxInstance health, controller versions and readiness.
- Every Kustomization and HelmRelease that is not Ready, or is stalled,
  failing, or whose last attempted revision differs from the applied one.
  Trace each to a root cause (`flux_trace_kubernetes_resource`, events).
  When the FluxReport and the resource listing show none of these, there is
  nothing to trace: say "nothing to trace" and the step is complete. Do not
  trace healthy objects to fill the step.
- Sources that fail to fetch.
- Suspended objects. "Suspended in Git" under "This run" lists every
  `suspend: true` with the commit that set it; add anything the FluxReport
  shows suspended in the cluster (date those from the `disable-<app>` commit in
  the recent-commits file under "This run"). `.agents/skills/flux-suspend.md` explains the convention. Never
  propose resuming anything. Report a suspension only when it is stale: more
  than 14 days old, and either nothing explains it (no open issue, no comment
  beside the field, no memory entry) or the comment's own exit condition has
  passed. Report it as Info with its age and the commit that suspended it.
- Tool pins. Compare "Runner Flux CLI" under "This run" with the cluster Flux
  version from `flux_get_flux_instance`. A mismatch is a Warning: the fix is
  bumping `FLUX_VERSION` in `claude-runner/Dockerfile` in the rwlove/containers
  repo (report it; don't open a PR).

## Shell

Run one plain command per call, with absolute paths. The shell runs only the
skill's three scripts, `python3 <checkout>/tools/lint-flux-ks.py`,
`flux version --client`, `flux migrate --dry-run ...` and
`git -C <checkout> status|rev-parse|ls-files`; anything else, including pipes,
`cd` compounds and other commands, is refused. Use Read, Grep and Glob for
everything else, and the recent-commits file for history. Put `validate.sh`'s
bundle under `/tmp`. You cannot push or reach the network from the shell. If a
command is refused, rewrite it to one of these forms or use a file tool, and
keep going.

## 3. Fixes (gitops-knowledge)

Check every proposed YAML change against the gitops-knowledge field index
(the plugin's remote schema MCP is not available in this lane). This lane opens no PRs: put each fix in the report
as a diff or exact edit, marked mechanical or needs-review.

## 4. Report

Before sending, drop every finding that is already tracked (an open issue or PR
in rwlove/home-ops: check with `github_search_issues` and
`github_search_pull_requests`), accepted in memory (`memory_search`), or by
design per your persona. Then:

- One or more findings left: call `notify_notify_rob` once. Use subject
  `GitOps audit (cluster) <date>: <n> findings (<mode>)` and agent `gitops-operator`.
  The body lists Critical, Warning, then Info. Each finding gives the
  object or file:line, the evidence, and the fix.
- Nothing left: send nothing.

Finish with a three-line plain-text summary on stdout (mode, finding counts,
fixes proposed) for the run log. Then print one last line, exactly one of:

- `COVERAGE: complete` only when every step above that applies to this mode
  ran to the end. Skipping or shortening any part of a skill's workflow (for
  example the best-practice or security phase) makes the run incomplete. The
  runner also checks your tool calls against the required steps.
- `COVERAGE: incomplete: <what was skipped and why>` otherwise, for example a
  tool that was unavailable or a check you did not finish.

Never use a substitute tool silently: if a `flux_*` tool fails, say so in the
COVERAGE line. The runner treats an incomplete run as failed and redoes it.
