# kagent

[kagent](https://kagent.dev) (CNCF sandbox) — a Kubernetes-native agent runtime.
Agents, models, and tools are CRDs; agents run on **local models** and are
consumable by Claude Code over MCP. This app deploys **both** the controller
**and** the in-repo agent fleet.

Part of the two-tier agent architecture (Claude cockpit + kagent local operators).
Full design, transition sequence, and kill-criteria:
`~/.claude-personal/plans/wild-tumbling-goblet.md`. Tool federation through the
Kuadrant mcp-gateway: `docs/src/kagent_mcp_gateway_migration.md`.

## What this deploys

| File | Purpose |
|---|---|
| `app/ocirepository-crds.yaml` + `helmrelease-crds.yaml` | `kagent-crds` chart (CRDs) — installed first |
| `app/ocirepository.yaml` + `helmrelease.yaml` | `kagent` controller chart (dependsOn crds) |
| `app/values.yaml` | local-model config + guardrails (fed via `configMapGenerator`) |
| `app/agent-*.yaml` (22) | the operator + concierge `Agent` CRDs, plus `agent-e2e-canary.yaml` (the watchdog's probe target) |
| `app/agenttemplate-<op>-operator.yaml` (5) | full `AgentTemplate` per operator persona (ml, network, smart-home, storage, infra) — the one source of truth its standalone `Agent` references via `template.ref` |
| `app/agenttemplate-<op>-operator-consult.yaml` (5) | read-only consult variant of each operator (same method text, no notify/PR tools) — the observability-operator's sub-agents |
| `app/agenttemplate-e2e-canary.yaml` | the watchdog canary's template: one read-only tool, no notify/PR tools |
| `app/resources/*.md` | prompt fragments, built into the `kagent-prompt-fragments` ConfigMap and pulled into prompts with `{{include}}` |
| `app/modelconfig-litellm.yaml` / `modelconfig-vllm-spark.yaml` | `ModelConfig`s pointing at the local model router / Spark |
| `app/remotemcpserver-mcp-gateway.yaml` | the **single** `RemoteMCPServer` every agent uses (tools federated through the gateway) |
| `app/harness-kagent.yaml` / `workerpool-kagent-default.yaml` | the 1.0 Agentic-Tooling-Engine execution substrate (pinned to the Spark) |
| `app/rotator-cronjob.yaml` + `rotator-rbac.yaml` | mints/rotates the gateway bearer the agents present |
| `app/httproute*.yaml` / `securitypolicy.yaml` / `servicemonitor.yaml` / `prometheusrule.yaml` | ingress, auth, and observability |

Chart version **1.0.1** (pinned, CRDs + controller; Renovate bumps the
`OCIRepository` tags). Values verified against `helm show values …@1.0.0`.

## Posture

- **Local inference only.** Agents route through `litellm` (`ai/litellm`) to
  Ollama (P40) and vLLM (Spark) — no cloud provider keys, zero Claude tokens.
- **Tools via the federated gateway.** All 21 agents consume the single
  `mcp-gateway` `RemoteMCPServer`; there are no per-backend `RemoteMCPServer`s
  (that migration completed — see the migration doc above). Egress is granted in
  three layers (substrate `credentialProvider` namespace policies +
  `EgressPolicy` CRs + the `ai` → backend CNP).
- **No bundled database.** kagent 1.0 dropped the bundled dev Postgres; it takes
  external Postgres connection strings from Secrets.
- **No prebuilt-agent subcharts.** 1.0 dropped the `k8s-agent` /
  `observability-agent` / `promql-agent` / `cilium-*` / bundled `grafana-mcp`
  subcharts; the fleet is the in-repo `Agent` CRDs instead, and operator agents
  consume the shared `mcp-system/grafana-mcp` through the gateway.
- **Unattended by construction.** `config.runtimeDefaults.builtinTools` disables
  the runtime's `ask_user`, bash, and file-search tools fleet-wide, so an agent
  can't suspend a cron run waiting for a human. Prompts don't need to repeat it.
- **Non-streaming model calls.** Every `ModelConfig` sets `stream: false`:
  streaming persists the task to Postgres once per chunk (kagent#3328) and
  nothing consumes the token stream.
- **Compaction at 85k tokens** (`harness-kagent.yaml`), well below the 262k vLLM
  window, leaving headroom for reasoning tokens and the next tool result.
- **Sessions expire after 48h idle.** Every A2A cron run and e2e-watchdog probe
  opens a fresh Session; the controller's built-in expiration worker
  (`config.sessions.idleTtl`, chart default 7d) deletes them, so clients never
  delete sessions themselves. Failed runs stay inspectable for 48h.

See `app/values.yaml` for the full 1.0 schema notes (what changed vs the 0.10.x
trial) and the local-model wiring.

## Agent CRD content

The `Agent`/`AgentTemplate` CRDs here hold **method + wiring** (model config, tool
list, system-prompt shape) — the persona *method*, not private facts, which agents
fetch at runtime via tools. The canonical persona source is
`~/.claude-personal/agents/*.md`.

### Operator templates and prompt fragments

- **One source of truth per operator.** Each of the five operators is a full
  `AgentTemplate` (tools + prompt). Its standalone `Agent` holds only wiring
  (`harnessRef`, `egressPolicyRefs`) plus `template.ref`. Edit the template, not
  the Agent.
- **Consult variants.** The observability-operator calls each operator as a
  sub-agent through `<op>-operator-consult`. It uses the same method fragment,
  read tools only, and a `consult.md` section that says to return findings to
  the caller. Sub-agents never email Rob or open a PR; the caller decides.
- **Fragments.** `app/resources/*.md` become the `kagent-prompt-fragments`
  ConfigMap (stable name, `disableNameSuffixHash`). A prompt pulls one in with
  `{{include "fragments/<file>.md"}}` once its `promptTemplate.dataSources`
  lists the ConfigMap with alias `fragments`. Shared fragments are
  `data-classification.md`, `lifecycle-churn.md`, `lookup-terminal.md`,
  `pr-rules.md`, `voice-operator.md`, `consult.md`, and
  `propose-then-execute.md`. Each operator also has a `<op>-operator.md` method
  fragment.
- **Render caveats.** A prompt with `promptTemplate` is a Go `text/template`.
  A literal `{{` in it or in a fragment breaks the render, and a missing key
  fails the agent revision. Included text is not re-rendered. Changing a
  fragment recompiles every agent that includes it. A server dry-run does not
  render includes, so prove the render with the e2e canary after merge.

## Observability

- **Controller metrics:** `controller.metrics` (values.yaml) exposes the
  controller's authenticated Prometheus listener (`:8443`, TLS + bearer token)
  on the `kagent-controller-metrics` Service; the chart ServiceMonitor scrapes
  it and binds `kagent-metrics-reader` to the Prometheus ServiceAccount.
  Built-in tool metrics come from `servicemonitor.yaml` (`:8085`).
- **Tracing:** `config.telemetry` and `config.runtimeDefaults.telemetry` send
  OTLP traces to the cluster collector (-> Tempo). Content capture is off
  (`captureContent: false`); agent prompts/tool I/O can carry Restricted data.
  The agent compiler adds the OTLP endpoint to each runtime's compiled egress
  automatically, so no EgressPolicy edit is needed.
- **Dead-man's switches** (`prometheusrule.yaml`): `KagentFleetTaskActivityStale`
  (operator tool path), `KagentConciergeCronStale` (concierge-agent driver
  CronJobs, two consecutive misses), and `KagentFleetE2EStale` (watchdog).
  The watchdog probes the dedicated `e2e-canary` Agent, whose template binds
  only `k8s_get_available_api_resources`: no notify or PR tool, so a probe
  cannot email Rob (the old ml-operator canary did, 2026-12-10 and
  2026-12-13). Its prompt includes a shared fragment, so it also proves the
  fragment render. Any other tool call still fails the probe
  (`stray-tool-call`, counted in `kagent_e2e_stray_tool_calls_total`).

## Verify before merge

```sh
flux build ks kagent --path ./kubernetes/apps/ai/kagent/app   # or: kustomize build
helm template kagent oci://ghcr.io/kagent-dev/kagent/helm/kagent --version 1.0.1 \
  -f kubernetes/apps/ai/kagent/app/values.yaml | less
```

After any infra/agent/content change, **prove the fleet works end to end** —
invoke a canary agent and confirm it reaches both the LLM and a tool
(`TASK_STATE_COMPLETED`); `ResolvedRefs`/`Ready`/flux-green alone do not prove it.
See `.agents/skills/kagent-e2e-verify.md`.

## Revert

Drop `./kagent/ks.yaml` from `kubernetes/apps/ai/kustomization.yaml` and delete this
directory → Flux prunes the controller, CRDs, and the agent fleet.
