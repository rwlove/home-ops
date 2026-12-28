# pr-mcp restricted-name filter

Status: **Implemented (filter ships OFF until the list Secret exists).**
Tracking: fleet todo (Vikunja)
Last updated: 2026-12-13

home-ops is public. A kagent agent that writes to GitHub must not leak a
restricted-tier name (a media-stack app name, a media file name or library
path). This page records which write paths exist, where the filter hooks in, and
how to roll it out and verify it.

## Which GitHub writes can a kagent agent reach?

Derived from `origin/main`, not remembered:

| Path | Write? | Notes |
|---|---|---|
| `github-mcp` (`github_*`) | No | The server runs `--read-only`; every write tool is skipped. The `kagent` virtual server lists only read tools (`github_get_*`, `github_list_*`, `github_search_*`, `github_pull_request_read`). |
| `pr-mcp` (`pr_propose_pr`) | **Yes, the only one** | Opens a PR against `rwlove/home-ops` with a token only the service holds. Reached by `homeops-operator`, `observability-operator` and the infra/ml/network/storage operator templates. |
| `notify-mcp` | No (email) | Out of scope here. |

So "the GitHub write tools used by kagent agents" is exactly one tool.
Widening `github-mcp` beyond `--read-only` must bring the same filter with it.

## Hook point

The filter lives **inside `pr-mcp`'s `propose_pr`**, next to its existing
guardrails (path allowlist, deny-dirs, credential regex, yamllint, schema).
This is the project's own extension point, and it is the one place that sees the
whole payload before the GitHub call is made.

Rejected alternatives:

- **Gateway-level filter (AuthPolicy / wasm / ext_proc on the `mcps` route).**
  An AuthPolicy on the `mcp-gateway` Gateway installs a fail-closed wasm shim on
  the shared Envoy and caused a fleet-wide outage once
  ([MCP Tool-Level Authorization postmortem](mcp_tool_authz_design.md)). It would
  also scan every backend's traffic to protect one tool. Not worth the blast
  radius.
- **A new proxy MCP in front of `github-mcp`.** It would filter writes that
  `github-mcp` does not expose (it is read-only), and add a hop.

## What is scanned

Before any GitHub request: `title`, `rationale` (the PR body), `agent`,
`file_path`, and the **added lines** of `new_content`. Lines already present in
the file on `main` are ignored, so a full-file edit that preserves a pre-existing
line is not blocked (manifests are exempt from the narrative scrub by
convention). A hit returns `{"ok": false, "error": "blocked: <field> (line N)
..."}` and makes no GitHub call. The error never echoes the matched text.

## Where the list comes from

One list for every consumer: the 1Password item `data-classification`, field
`restricted_app_names`. Format: `|`- or newline-separated plain words, `#`
comments, and `re:`-prefixed regexes for library-path shapes; pr-mcp,
`tools/lint-data-classification.py` and the Windmill audit share the parser.
It is delivered by the `pr-mcp-restricted-names` ExternalSecret into the env
var `DATACLASS_APP_NAMES`. The Windmill audit reads the same item through the
`windmill-workflows` ExternalSecret. The CI secret and the local file are
copies that `just k8s dataclass-sync` pushes, and `--check` compares entry
counts across all of them (including this pod's
`prmcp_restricted_filter_entries`). It is never in Git or the image.

## Fail-safe behavior

- **List absent** (Secret not created, or old image): filter OFF, clean writes
  work, the pod logs `restricted-name filter: OFF - no list loaded`. The Secret is
  loaded through an `optional` `envFrom`, so a missing Secret cannot block pod
  start.
- **`RESTRICTED_FILTER_REQUIRED: "true"`** (set since 2026-12-13): an empty
  list rejects every write (fail closed). If the ExternalSecret stops syncing
  or the 1Password item is removed, `pr_propose_pr` returns an error instead of
  posting unchecked; restore the item to recover (Reloader restarts the pod
  when the Secret changes).
- **Alerting:** a failed sync fires the cluster-wide `ExternalSecretNotReady`.
  A sync that succeeds with an empty list, or a deleted Secret, fires
  `PrMcpRestrictedFilterEmpty` (required but nothing loaded, 5m), from the
  pod's `prmcp_restricted_filter_*` gauges. `MCPBackendScrapeFailed`
  (`backend: pr`) fires if those gauges stop being scraped.
- A malformed `re:` entry is skipped and counted, never raised. The count is
  exported as `prmcp_restricted_filter_skipped` (set at pod start), and
  `PrMcpRestrictedFilterSkipped` fires if it stays above 0 for 10m, because a
  skipped entry is not enforced. `just k8s dataclass-sync --check` reports the
  same count (expected 0). The gauge ships in a pr-mcp image newer than
  v0.3.0-1; until the pin moves, the series is absent and the alert cannot fire.

## Rollout and end-to-end verification

1. Create the 1Password item `data-classification` with property
   `restricted_app_names` (the existing list). Confirm the ExternalSecret
   `pr-mcp-restricted-names` is `SecretSynced`.
2. Release the `pr-mcp` image from the containers PR, let Renovate bump the tag.
3. Federation ladder after the pod rolls: broker Ready; `pr-tools`
   MCPServerRegistration Ready and still resolving `pr_propose_pr`; the `kagent`
   virtual server tool count unchanged; the `mcp-gateway` RemoteMCPServer
   discovery succeeded; the operator Agents `Ready` + `ResolvedRefs`.
4. Pod log shows `restricted-name filter: ACTIVE (entries=N ...)`.
5. Call `pr_propose_pr` through the broker with a placeholder-containing title
   against a throwaway path: expect `blocked: title ...` and **no** branch on
   GitHub. Then a clean call: expect a PR URL. Close the test PR.
6. Set `RESTRICTED_FILTER_REQUIRED: "true"` in a follow-up PR.

Rollout record (2026-12-13): steps 1-4 done (v0.3.0, `ACTIVE (entries=17
skipped=0)`, broker renegotiated, all Agents Ready). Step 5's live calls were
skipped: a blocked call needs a real restricted name in the request, and a
clean call opens a throwaway PR on this public repo. The unit tests cover both
paths (`pr-mcp/tests` in rwlove/containers). Step 6 done.

Rollback: revert the PR; `pr-mcp` is stateless.
