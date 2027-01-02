# claude-jobs — unattended Claude Code jobs in the cluster

Headless `claude -p --agent <persona>` CronJobs on the Max subscription, for
recurring work that needs Claude's reasoning and tool use and should not depend
on a laptop being awake. The routing rules (when a job belongs here rather than
local-cron/kagent) live in
[`.agents/instructions/automation-routing.md`](../../../../.agents/instructions/automation-routing.md).

## Jobs

| CronJob | Schedule | Persona | Output |
|---|---|---|---|
| `claude-jobs-gitops-audit` | Sat 02:30 ET (off-hours; shadows the Sat 09:00 workstation timer until it retires) | `gitops-operator` + fluxcd/agent-skills | A problems-only email via `notify_notify_rob`, report only (no PRs yet) |

## How a job runs

- **Image:** `ghcr.io/rwlove/claude-runner` (rwlove/containers). It carries
  Claude Code, the Flux tooling and the fluxcd/agent-skills tree as a local
  marketplace.
- **Auth:** a `claude setup-token` token in this lane's own 1P item
  (`claude-jobs`, field `claude_code_oauth_token`), so it can be revoked alone.
  It is subscription auth only; no `ANTHROPIC_API_KEY` anywhere.
- **No secret in the environment.** Both credentials are files under
  `/var/run/claude-jobs`. The runner passes the Claude token on a file
  descriptor (`CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR`) per call and refuses
  to start if one is set as an env var; `mcp.json`'s `headersHelper`
  (`resources/mcp-headers`) reads the gateway bearer. A Bash tool call can
  read the environment, so nothing the agent can reach holds a credential.
- **Tools:** the gateway's `claude-jobs` consumer route. Its virtual server is
  read-only plus the email sink, and the gateway checks every `tools/call`
  against that set, so a job can't reach a tool outside it even by name. The
  token is minted daily into `claude-jobs-mcp-gateway-jwt` by the rotator in
  `ai/claude-jobs-mcp-auth`. Within that, each run passes an explicit
  `--allowedTools` list with `--permission-mode dontAsk`.
- **Shell:** only the skill's three scripts, `tools/lint-flux-ks.py`,
  `flux version --client`, `flux migrate --dry-run` and read-only
  `git -C <checkout>` verbs. Most other CLIs (helm, kustomize, find, yq,
  `git log`/`grep`/`diff`, `date`) have a flag that runs a command, writes a
  file or echoes one, so they are not on the list; the runner writes the
  recent git history to a file instead. Read is scoped to the job's own trees;
  `/proc`, `/sys`, `/dev`, `/etc`, `/run`, `/var` and the secrets are denied.
  Tested against a fixture (injection via `;`, `&&`, `|`, `$(...)`, secret
  reads through Read/Grep/Glob, `date -f`, `env`).
- **Network:** the CNP allows only the gateway edge, the vault's CouchDB and,
  by name, `api.anthropic.com`, `github.com` and `schemas.fluxoperator.dev`.
  An `egressDeny` cuts the job off from the rest of the `ai` namespace, which
  the baseline intra-namespace policy would otherwise open.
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
   `ai` (the pod can't start without it: it is a projected volume).
3. Rob runs `claude setup-token` and stores the token in 1P item `claude-jobs`,
   field `claude_code_oauth_token`.
4. Remove `suspend: true` from `ks.yaml`. Flux creates the ExternalSecrets, the
   PVC and the still-suspended CronJob.
5. Test run:
   `kubectl -n ai create job --from=cronjob/claude-jobs-gitops-audit gitops-audit-test`.
   Pass means the log shows the preflight passing, the run ends
   `COVERAGE: complete` with no gate failure, and any findings email arrives
   with `(cluster)` in its subject.
6. Remove `suspend: true` from the CronJob. After two gated scheduled runs,
   retire the workstation timer (private ansible role `desktop/gitops_audit`).

## Adding a job

Follow the recipe in `automation-routing.md`: a persona from the vault, a
runner script and prompt under `app/resources/`, an explicit tool allowlist, a
deterministic preflight and coverage gate, a problems-only email, a weekly
cadence, shipped suspended. If the job needs a gateway tool outside the
`claude-jobs` virtual server, add it there (read-only tools only) and
regenerate the call-time authz.
