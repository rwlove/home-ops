# Automation routing — where recurring work runs

This file is the decision layer: *what runs where*. It exists to stop two
failure modes: Claude-tier work burning the Max subscription that also feeds
interactive sessions, and unattended loops reaching a mutating surface.

Claude Code runs interactively, on workstation timers, and in the cluster as
unattended CronJobs in `ai/claude-jobs` (plus the older single-purpose
`ai/feature-advisor`). The retired `claude-runner` app (a shell pod and
CronJobs, retired in #14043) and Hermes (#14724, #14688, #14851) are not coming back: there is no
in-cluster interactive shell and no always-on Claude service. Everything else
in-cluster runs on local models and costs zero Anthropic tokens.

## Execution lanes — pick one deliberately

| Lane | Use for | Cost |
|---|---|---|
| **Interactive** (laptop or workstation `claude`) | Exploratory, iterative, needs judgment or approval; anything destructive | Max quota (interactive) |
| **In-cluster Claude job** (`ai/claude-jobs` CronJob, headless `claude -p --agent <persona>`) | Recurring, unattended, needs Claude reasoning / multi-step tool use, read-only; output is an email (draft PRs later). The default for new Claude-tier jobs: it doesn't depend on a laptop being awake | Max quota (unattended) |
| **Workstation Claude timer** (systemd user timer, same shape) | Claude-tier jobs that need workstation-only state or tools (today: draft PRs through pre-commit + `flate`) | Max quota (unattended) |
| **local-cron + kagent** (`ai/local-cron`, `ai/kagent`) | Summarize / classify / triage / digest on a schedule; read-only agent checks; PR-only doers | **Zero Anthropic tokens** |
| **Windmill** (`home/windmill`) | Deterministic scheduled flows with no model in the loop (e.g. `workaround-watcher`, `windmill-failure-watcher`) | None |
| **Not automated** | One-off, destructive, high blast radius, or needs human approval | — |

Default to **local-cron/kagent** for anything that is really summarize,
classify or triage (HOMELAB-SPEC Layer 6). Use a Claude-tier lane only when a
local model cannot do the reasoning or tool use, and prefer the in-cluster job
over a workstation timer. Needs a mutating cluster
tool (kubectl apply, HA/Omada control)? It is **not unattended**: do it
interactively with Rob as the gate.

## Claude-tier jobs: in-cluster and workstation

**In-cluster** (`kubernetes/apps/ai/claude-jobs/`, its README is authoritative
for mechanics): the `claude-runner` image, the subscription token, the persona
from the vault, a fresh public clone, and the gateway's `claude-jobs` consumer
route. The first job is the weekly Flux GitOps audit, report only, shadowing
the workstation timer until two gated cluster runs pass.

**Workstation:** installed from git by the private ansible repo (role
`desktop/gitops_audit`, rwlove/ansible#97/#98). The first instance is the
weekly Flux GitOps audit: the `gitops-operator` persona plus
fluxcd/agent-skills, Saturday 09:00 ET, a problems-only email and at most 3
draft PRs.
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
   swallows the prompt. Allow only shell commands that can't run, write or
   echo an arbitrary file (a leading-wildcard rule matches anything; helm,
   kustomize, find, yq, `git log`/`diff` and `date -f` all can), and keep
   credentials out of the environment: pass them as files (see
   `kubernetes/apps/ai/claude-jobs/README.md`).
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
7. **Reproducible:** the CronJob or timer, runner and prompt come from git
   (home-ops or ansible); the persona comes from the vault. No hand-edited
   state.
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
   allowlist (Prometheus, Loki) or the drop is silent. A local-cron job reaches
   gateway tools through kagent, never by dialing the gateway itself.
5. **Sink:** private email via notify-mcp. Public (GitHub issue) only for
   genuinely public content.
6. Emit a last-run signal so a silently broken job is visible.

## Unattended loops and the MCP gateway

Since stage 4 (2026-12-27) the gateway enforces each consumer's virtual server
on every `tools/call` (`docs/src/mcp_gateway_access_design.md`). An unattended
Claude lane therefore gets the gateway only as its **own** consumer:
`claude-jobs`, whose virtual server is read-only tools plus the email sink. It
never borrows the laptop's or kagent's route or token, and never picks a
virtual server by header. A job that needs another tool adds a read-only tool
to the `claude-jobs` virtual server; a job that needs a mutating tool is not
unattended. `tools/lint-unattended-claude-mcp.py` enforces this for
`claude-jobs`/`claude-runner`-named paths.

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
