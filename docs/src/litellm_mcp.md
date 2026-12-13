# LiteLLM MCP — inspecting the model gateway

`litellm-mcp` gives Claude (laptop) a read-only view of the in-cluster
[LiteLLM](https://docs.litellm.ai/) proxy, so a session no longer has to
`kubectl port-forward` to it to see which model aliases exist, how they fail
over, or whether a backend is healthy.

| | |
|---|---|
| **Backend** | `ghcr.io/rwlove/mcp-openapi-proxy` (generic OpenAPI → MCP bridge, the same image `tim-mcp`, `vikunja-mcp` and friends use) |
| **Manifests** | `kubernetes/apps/ai/litellm-mcp/` (Deployment, Service, ReferenceGrant, OpenAPI subset) and `kubernetes/apps/mcp-system/litellm-mcp/` (HTTPRoute, broker egress CNP, `MCPServerRegistration`) |
| **Tool prefix at the gateway** | `litellm_` |
| **Virtual server** | Listed in `mcp-system/laptop` only, and in the unscoped full catalog. Not listed in the `kagent`, `concierge` or `openwebui` virtual servers. A virtual server scopes `tools/list`; it does not enforce `tools/call`, so any caller with a gateway token that names a `litellm_` tool directly can still call it. Reachability is gated by the gateway's Authelia-issued token, not by the virtual server. |
| **Auth upstream** | None. LiteLLM runs no-auth and CNP-gated (see `kubernetes/apps/ai/litellm/app/config.yaml`), so this bridge holds no credential and needs no ExternalSecret. |

## Why a bridge over a hand-authored OpenAPI subset

- LiteLLM upstream ships no MCP server for its own admin or model API. Its
  "MCP gateway" feature proxies *other* MCP servers; it exposes no tool that
  lists models or reports health.
- The community LiteLLM MCP servers are single-maintainer projects with no
  license file. The OpenAPI-driven ones register every LiteLLM endpoint,
  including key and model mutation, which the gateway cannot authorise per tool.
- The `mcp-openapi-proxy` bridge is already federated for seven other
  backends. Pointing it at a spec that declares only the paths we want is
  configuration, not new code. The spec limits which **paths and methods** the
  bridge can reach; it does not constrain the **arguments**. In
  `mcp-openapi-proxy` 0.4.0 (`server_lowlevel.py`) tool arguments are forwarded
  verbatim: no schema validation (the `maxLength`, `maximum` and `enum` limits in
  the spec are advisory), no request timeout, and a synchronous `requests` call,
  so one slow upstream call can stall the bridge's event loop for every caller.

## Tools

Federated name = `litellm_` + the bridge's native `get_<path>` name.

| Tool | LiteLLM path | Use |
|---|---|---|
| `litellm_get_v1_models` | `GET /v1/models` | Aliases served (`strong`, `strong-fallback`, `fast`, `fast-fallback`, `decompile`) and token limits |
| `litellm_get_model_group_info` | `GET /model_group/info` | Per-alias providers, limits, supported params (`model_group` scopes it) |
| `litellm_get_router_settings` | `GET /router/settings` | Fallback chains, retries, timeout, pre-call checks |
| `litellm_get_health_readiness` | `GET /health/readiness` | Proxy readiness; does not probe backends |
| `litellm_get_health` | `GET /health?model=<alias>` | Live per-deployment probe. `model` is required: the unscoped sweep probes every backend and takes 60 s+ when one is down |

Not available, by design of this deployment: spend, usage, key and team
endpoints. LiteLLM runs without a database, so they return 500. Use the
Prometheus tools for usage.

## Accepted risk

Robert decided 2026-12-12: the gateway's Authelia-issued token is accepted as sufficient protection for GET-only reads (models, model-group info, router settings, health/readiness, scoped health). There is no completion tool. Revisit if the spec ever gains a non-GET path.

## Data tier

The tools return Internal-tier cluster metadata only (aliases, limits, fallback config, health). There is deliberately no completion tool: a completion would put prompt and reply content into a remote model's context and load the LiteLLM replicas shared with kagent and other callers. Run test completions from local code against the OpenAI-compatible API (below). `litellm_get_health` with a `model` is a real round-trip to the backend.

## Scripts that need the OpenAI-compatible API

A script is not an MCP client. Two paths already exist and need no new route:

- **In-cluster:** `http://litellm.ai.svc.cluster.local:4000/v1` from a pod in the
  `ai` namespace (intra-namespace allow), or from `ate-system` via the
  `litellm-allow-ate-egress` policy.
- **From the LAN (laptop or other host):** `vllm-driver-spark` is published on the
  internal gateway as `https://vllm-driver-spark.${SECRET_DOMAIN}/v1`, with the
  `-public` SecurityPolicy that exempts OpenAI-compatible inference APIs from the
  gateway's default extAuth. It serves the model behind the `strong` alias
  (`qwen3.6-35b-a3b`) directly, with no LiteLLM failover to the P40. The `ollama`
  route does the same for the `fast` alias model.

LiteLLM itself has **no** route on the internal gateway. That is deliberate: it
runs without a master key, so a route would publish an unauthenticated proxy
(the standing risk acceptance in `config.yaml` says to revisit if its network
boundary ever loosens). If LAN callers ever need the LiteLLM failover chain, the
route has to come with an auth design (master key or a gateway extAuth carve-out)
reviewed by the security operator, not as a `-public` route.

## Verification after a change

1. Broker pod `mcp-system/mcp-gateway` Ready; no `upstream connection failure`
   for `litellm-mcp` in its logs.
2. `MCPServerRegistration/litellm-tools` Ready, and the broker resolves 5
   `litellm_*` tools.
3. `MCPVirtualServer/laptop` lists the five names; `kagent`, `concierge`, `openwebui`
   tool counts are unchanged.
4. `litellm_get_v1_models` returns the five aliases; `litellm_get_health` with
   `model=strong` returns one healthy endpoint.
5. `tools/mcp-stateless-sweep.sh` still passes (`litellm-tools` is on its
   allowlist alongside the other openapi-proxy bridges).
