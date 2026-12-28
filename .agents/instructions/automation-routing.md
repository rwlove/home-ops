# Automation routing — where recurring work runs

This file is the decision layer: *what runs where*. It exists to stop two
failure modes: Claude-tier work burning the Max subscription that also feeds
interactive sessions, and unattended loops reaching a mutating surface.

There is **no in-cluster Claude/Anthropic execution lane**. The `claude-runner`
app (CronJobs + shell) was retired in #14043 and Hermes was removed in
PRs #14724, #14688 and #14851. Claude Code runs only interactively or on the
workstation. In-cluster automation runs on local models and costs zero
Anthropic tokens.

## Execution lanes — pick one deliberately

| Lane | Use for | Cost |
|---|---|---|
| **Interactive** (laptop or workstation `claude`) | Exploratory, iterative, needs judgment or approval; anything destructive | Max quota (interactive) |
| **Workstation Claude timer** (systemd user timer, headless `claude -p --agent <persona>`) | Recurring, unattended, needs Claude reasoning / multi-step tool use, read-mostly; output is an email plus at most a few draft PRs | Max quota (unattended) |
| **local-cron + kagent** (`ai/local-cron`, `ai/kagent`) | Summarize / classify / triage / digest on a schedule; read-only agent checks; PR-only doers | **Zero Anthropic tokens** |
| **Windmill** (`home/windmill`) | Deterministic scheduled flows with no model in the loop (e.g. `workaround-watcher`, `windmill-failure-watcher`) | None |
| **Not automated** | One-off, destructive, high blast radius, or needs human approval | — |

Default to **local-cron/kagent** for anything that is really summarize,
classify or triage (HOMELAB-SPEC Layer 6). Use the workstation timer only when
a local model cannot do the reasoning or tool use. Needs a mutating cluster
tool (kubectl apply, HA/Omada control)? It is **not unattended**: do it
interactively with Rob as the gate.

## Workstation Claude timer

The pattern is installed from git by the private ansible repo (role
`desktop/gitops_audit`, rwlove/ansible#97/#98). The first instance is the
weekly Flux GitOps audit: the `gitops-operator` persona plus
fluxcd/agent-skills, Saturday 09:00 ET, a problems-only email and at most 3
draft PRs. It runs on the workstation, not in the cluster.
The second is the weekly reference-repo review (role
`desktop/reference_repo_review`, skill `.agents/skills/reference-repo-review.md`):
Saturday 03:30 ET, report emailed at 05:00 ET, and at most one draft PR
that updates `.agents/reference-repos.yaml`.

Recipe for any Claude-tier recurring job:

1. **Persona + prompt:** `claude -p --agent <persona>`; read-only source,
   reason, one sink message. Tier the output (no secrets, media names,
   internal hostnames, restricted app names).
2. **Permissions:** an explicit `--allowedTools` / `--disallowedTools`
   allowlist, never skip-permissions. Cap `--max-turns`. `--allowedTools` is
   variadic: put a single-value flag between it and the positional prompt or it
   swallows the prompt.
3. **Preflight (deterministic):** prove the persona actually binds its MCP
   tools by reading the stream-json `init` event. A partial wildcard in a
   persona's `tools:` (for example `mcp__lovenet-gateway__flux_*`) binds
   nothing; list tools by full name.
4. **Coverage gate (deterministic):** the runner checks the transcript's tool
   calls against the required set. Never trust the agent's self-reported
   completion.
5. **Failure path:** a failed preflight, gate or run sends a minimal
   failure-notice email. State advances only on a gated success.
6. **Sink:** problems-only email via `notify_notify_rob`. No all-clear mail.
7. **Reproducible:** timer, unit, runner and persona wiring all come from
   git (ansible). No hand-edited workstation state.
8. **Cadence:** weekly by default; justify anything faster against quota.

## local-cron + kagent

`kubernetes/apps/ai/local-cron/` CronJobs call local-GPU models (litellm to
Spark vLLM / P40 Ollama) and/or invoke kagent agents; the README there is
authoritative for each job. Two shapes:

- **`*-triage` / digests (read-only):** ask a read-only kagent operator agent
  to sweep, then email **only** a real problem. `ALL CLEAR` is silent. False
  positives are fixed deterministically in the harness (`*_verify.py` checks
  against ground truth), not by prompt wording.
- **`*-doer` (higher trust, PR-only):** the agent emits a structured intent
  proposal; the pipeline validates it (schema, path allowlist, action
  allowlist), applies the diff to a fresh clone, and opens a PR with a scoped
  token. The pipeline writes the diff, the model never holds the token, and
  nothing is ever merged automatically.

Adding a CronJob:

1. Copy the closest existing `cronjob-*.yaml` (same runner script family).
2. **Ship suspended**, run manually
   (`kubectl -n ai create job --from=cronjob/<name> <name>-test`), read the
   output, then unsuspend. A manual run emails Rob.
3. **Hardening block:** non-root 1000, `readOnlyRootFilesystem`, drop `ALL`,
   `RuntimeDefault` seccomp, tmpfs work dirs, zero-RBAC SA with
   `automountServiceAccountToken: false` (scoped read-only RBAC only if the job
   truly needs it), `k8tz.io/inject: "false"`, `activeDeadlineSeconds`,
   `backoffLimit`, `concurrencyPolicy: Forbid`.
4. **CNP:** narrow egress only; add the job to the destination's ingress
   allowlist (Prometheus, Loki) or the drop is silent. **Never the MCP
   broker.**
5. **Sink:** private email via notify-mcp. Public (GitHub issue) only for
   genuinely public content.
6. Emit a last-run signal so a silently broken job is visible.

## Unattended loops never get the broker

The MCP broker has no per-tool authz, so reachability means the full mutating
surface. Unattended work (CronJobs, workstation timers) uses read-only
Prometheus/Loki/APIs and scoped RBAC, never the mutating broker surface.
`tools/lint-claude-runner-no-broker.py` blocks `claude-runner`-named paths
wired to the broker; the rule applies to any unattended lane.

## Quota governance

Claude-tier draw comes from the single Max subscription shared with
interactive sessions. Quota is the scarce resource, not compute. Keep the sum
of timer draw modest, prefer local-cron/kagent whenever a local model can do
the job, and throttle timers first (lengthen the interval, disable the unit)
if interactive use starts hitting limits.

## Kill criteria

Retire an automated job (delete its CronJob or disable its timer) if the
useful-output rate is under 30% after 2 weeks, OR there is zero acted-upon
output in 14 days, OR more than 5 noise outputs land in any 7-day window.

## What this is NOT

- Not app documentation. `kubernetes/apps/ai/local-cron/README.md` owns
  per-job mechanics; the ansible role owns the workstation timer's install.
- Not a place for destructive or approval-gated work: that stays interactive.
