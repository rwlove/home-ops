# claude-jobs — unattended Claude Code jobs in the cluster

Headless `claude -p --agent <persona>` CronJobs on the Max subscription, for
recurring work that needs Claude's reasoning and tool use and should not depend
on a laptop being awake. The routing rules (when a job belongs here rather than
local-cron/kagent) live in
[`.agents/instructions/automation-routing.md`](../../../../.agents/instructions/automation-routing.md).

## Jobs

| CronJob | Schedule | Persona | Output |
|---|---|---|---|
| `claude-jobs-gitops-audit` | Sat 10:00 ET (shadow run; moves to 09:00 when the workstation timer retires) | `gitops-operator` + fluxcd/agent-skills | A problems-only email via `notify_notify_rob`, report only (no PRs yet) |

## How a job runs

- **Image:** `ghcr.io/rwlove/claude-runner` (rwlove/containers). It carries
  Claude Code, the Flux tooling and the fluxcd/agent-skills tree as a local
  marketplace.
- **Auth:** `CLAUDE_CODE_OAUTH_TOKEN` from `claude setup-token`, the same 1P
  item `ai/feature-advisor` reads. It is subscription auth only; no
  `ANTHROPIC_API_KEY` anywhere.
- **Tools:** the gateway's `claude-jobs` consumer route. Its virtual server is
  read-only plus the email sink, and the gateway checks every `tools/call`
  against that set, so a job can't reach a tool outside it even by name. The
  token is minted daily into `claude-jobs-mcp-gateway-jwt` by the rotator in
  `ai/claude-jobs-mcp-auth`. Within that, each run passes an explicit
  `--allowedTools` list with `--permission-mode dontAsk`.
- **Persona:** read from the Obsidian vault (the canonical copy) by a
  livesync-cli native sidecar, the same bridge `ai/memory-sync` uses. The
  runner container mounts only the vault's persona directory.
- **Repo:** a fresh clone of the public home-ops repo in the pod's scratch dir.
- **Gates:** a one-turn preflight proves the persona binds its gateway tools
  and the token works. A coverage gate checks the transcript for the tool
  calls each step requires. A failed gate sends a short failure email and the
  Job fails (no retry: a rerun spends quota again). State (the last good SHA
  and the last 30 run logs) advances only on a gated success, on the
  `claude-jobs-state` PVC.
- **Quota:** each run has `--max-budget-usd` (a list-price estimate),
  `--max-turns`, `concurrencyPolicy: Forbid` and `activeDeadlineSeconds`.

## Activation (ships suspended)

1. The `claude-runner` image tag in the CronJob is published (rwlove/containers
   `claude-runner-v2.1.358`).
2. The gateway consumer is live: the `claude-jobs` route and virtual server,
   the `mcp-claude-jobs` Authelia client and its 1P item, and the rotator app.
   Fire the rotator once and confirm `claude-jobs-mcp-gateway-jwt` exists in
   `ai`.
3. Remove `suspend: true` from `ks.yaml`. Flux creates the ExternalSecrets, the
   PVC and the still-suspended CronJob.
4. Test run:
   `kubectl -n ai create job --from=cronjob/claude-jobs-gitops-audit gitops-audit-test`.
   Pass means the log shows the preflight passing, the run ends
   `COVERAGE: complete` with no gate failure, and any findings email arrives
   with `(cluster)` in its subject.
5. Remove `suspend: true` from the CronJob. After two gated scheduled runs,
   retire the workstation timer (private ansible role `desktop/gitops_audit`)
   and move the schedule to 09:00.

## Adding a job

Follow the recipe in `automation-routing.md`: a persona from the vault, a
runner script and prompt under `app/resources/`, an explicit tool allowlist, a
deterministic preflight and coverage gate, a problems-only email, a weekly
cadence, shipped suspended. If the job needs a gateway tool outside the
`claude-jobs` virtual server, add it there (read-only tools only) and
regenerate the call-time authz.
